import asyncio
import json
from functools import partial
from unittest.mock import Mock

import pytest

from hostbox.egress import docker as egress
from hostbox.host import builds
from hostbox.runtime.docker import DockerRuntime

TAG = egress.tag()
BEFORE = {"sha256:other": "", "sha256:old": ""}  # each image by id, and its parent
STEPS = (("sha256:debian", ""), ("sha256:s1", "sha256:debian"),
         ("sha256:s2", "sha256:s1"), ("sha256:p", "sha256:s2"))  # fmt: skip


class Engine:
    """Images by id with their parents. The build pulls its base and makes two steps
    and the image on it, and answers in many documents."""

    def __init__(self, tags=()):
        self.parents, self.tags, self.builds = dict(BEFORE), dict(tags), 0

    async def request(self, method, path, body=None, **options):
        if path == "/images/json?all=1":
            return 200, [{"Id": image} for image in self.parents]
        if path.startswith("/build?"):
            self.builds += 1
            self.parents |= dict(STEPS)
            self.tags[TAG] = "sha256:p"
            raise ValueError("many documents")
        image = self.tags.get(path.removeprefix("/images/").removesuffix("/json"))
        image = image or path.removeprefix("/images/").removesuffix("/json")
        if image not in self.parents:
            return 404, {"message": "No such image"}
        return 200, {"Id": image, "Parent": self.parents[image]}


def runtime(engine, data):
    noting = partial(builds.proxy_image, data)
    return DockerRuntime("ours", Mock(request=engine.request), proxy_built=noting)


def recorded(data):
    return [
        json.loads(path.read_text()) if path.exists() else None
        for path in (data / "images.json", data / "built.json")
    ]


def test_the_proxy_image_hostboxd_builds_is_recorded_with_its_chain(tmp_path):
    """Each image the build made or pulled, parents first, and the tag, for the purge;
    nothing the engine held before."""
    engine = Engine()
    asyncio.run(runtime(engine, tmp_path)._ensure_image())
    images, built = recorded(tmp_path)
    assert images["images"] == ["sha256:debian", "sha256:s1", "sha256:s2", "sha256:p"]
    assert images["pulled"] == ["sha256:debian"]
    assert images["made"] == ["sha256:s1", "sha256:s2", "sha256:p"]
    assert built == {TAG: {"gave": "sha256:p", "before": ""}}


def test_a_chain_whose_walk_failed_claims_no_pulled_base(tmp_path):
    """A parent the engine did not answer for leaves the chain short of its root, so
    the last image found is claimed as neither made nor pulled."""
    engine = Engine()
    answer = engine.request

    async def busy(method, path, body=None, **options):
        if path == "/images/sha256:s1/json":
            return 500, {"message": "busy"}
        return await answer(method, path, body, **options)

    engine.request = busy
    asyncio.run(runtime(engine, tmp_path)._ensure_image())
    images, _ = recorded(tmp_path)
    assert images["images"] == ["sha256:s2", "sha256:p"]
    # The walk stopped at s2, so whether s2 was made or pulled is not known.
    assert not images.get("pulled") and images["made"] == ["sha256:p"]


def test_a_proxy_image_hostboxd_did_not_build_is_not_recorded(tmp_path):
    """Another install's, or one the owner made: the engine had it, so it stays."""
    engine = Engine({TAG: "sha256:old"})
    asyncio.run(runtime(engine, tmp_path)._ensure_image())
    assert engine.builds == 0
    images, built = recorded(tmp_path)
    assert not (images or {}).get("images") and not built


def test_a_build_killed_before_its_record_is_recorded_by_the_next_hostboxd(tmp_path):
    """The listing is kept before the build, so the next run knows what came since."""
    engine = Engine()
    builds.proxy_image(tmp_path, TAG, list(BEFORE))
    engine.parents |= dict(STEPS)
    engine.tags[TAG] = "sha256:p"
    asyncio.run(runtime(engine, tmp_path)._ensure_image())
    images, built = recorded(tmp_path)
    assert engine.builds == 0 and images["images"][-1] == "sha256:p"
    assert built[TAG]["gave"] == "sha256:p"


def test_a_tag_the_owner_put_on_another_image_later_is_not_taken_at_a_restart(tmp_path):
    """The listing is of one build. Once that build is recorded it is dropped, so the
    next `hostboxd` takes nothing the owner made since under the same name."""
    engine = Engine()
    asyncio.run(runtime(engine, tmp_path)._ensure_image())
    engine.parents |= {"sha256:theirs0": "", "sha256:theirs": "sha256:theirs0"}
    engine.tags[TAG] = "sha256:theirs"
    asyncio.run(runtime(engine, tmp_path)._ensure_image())
    images, built = recorded(tmp_path)
    assert not {"sha256:theirs0", "sha256:theirs"} & set(images["images"])
    assert built[TAG]["gave"] == "sha256:p" and TAG not in images["before"]


def test_a_build_that_gave_no_image_leaves_no_listing_to_claim_a_later_one(tmp_path):
    """A failed build's listing is dropped, so a tag the owner makes next is theirs."""
    engine = Engine()
    made = engine.request

    async def failing(method, path, body=None, **options):
        if path.startswith("/build?"):
            raise ValueError("many documents")
        return await made(method, path, body, **options)

    engine.request = failing
    try:
        asyncio.run(runtime(engine, tmp_path)._ensure_image())
    except Exception as error:
        assert "did not build" in str(error)
    assert TAG not in recorded(tmp_path)[0]["before"]


MALFORMED = [("built.json", f'{{"{TAG}": 1}}'), ("built.json", "[]"),
             ("built.json", '{"t": {"gave": 1, "before": ""}}'),
             ("images.json", '{"images": "sha256:p"}'),
             ("images.json", '{"before": []}'), ("images.json", '{"made": [1]}'),
             ("images.json", '{"before": [1]}'), ("images.json", '{"before": "bad"}'),
             ("images.json", '{"before": true}'),
             ("images.json", '{"images": [')]  # fmt: skip


@pytest.mark.parametrize(("name", "text"), MALFORMED)
def test_hostboxd_builds_its_proxy_whatever_shape_a_record_has(
    tmp_path, caplog, name, text
):
    """The record stays as it was, the build goes on, and one line says what a purge
    then leaves."""
    (tmp_path / name).write_text(text)
    engine = Engine()
    asyncio.run(runtime(engine, tmp_path)._ensure_image())
    assert engine.builds == 1 and (tmp_path / name).read_text() == text
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(said) == 1 and str(tmp_path / name) in said[0]
    assert "a purge" in said[0]
