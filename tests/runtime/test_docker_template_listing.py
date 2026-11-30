import asyncio
import json
from urllib.parse import parse_qs, urlsplit

from hostbox.runtime.docker import TEMPLATE, DockerRuntime


def image(version, *tags):
    return {"Id": f"sha256:{version * 64}"[:71], "Labels": {TEMPLATE: "base"},
            "RepoTags": [f"hostbox-template-base:{t}" for t in tags]}  # fmt: skip


class Engine:
    """Each build leaves untagged images that carry the template's label, and the
    engine reads every image it lists, about 5 ms each on a busy host: with `all=1`
    it lists those too."""

    def __init__(self, *images):
        self.images, self.served = list(images), 0

    async def request(self, method, path, body=None, **_):
        url, query = urlsplit(path), parse_qs(urlsplit(path).query)
        assert (method, url.path) == ("GET", "/images/json")
        keys = json.loads(query["filters"][0])["label"]
        every = query.get("all") == ["1"]
        found = [x for x in self.images if (x["RepoTags"] or every)
                 and all(k in x["Labels"] for k in keys)]  # fmt: skip
        self.served += len(found)
        return 200, found


def test_a_create_lists_only_the_tagged_template_images():
    """A create lists the templates, so its answer waits for the listing."""
    tagged = [image("a", "aaaaaaaaaaaa"), image("b", "bbbbbbbbbbbb", "latest")]
    engine = Engine(*tagged, *(image(str(n)) for n in range(10)))
    listed = asyncio.run(DockerRuntime("ours", engine).list_templates())
    assert [t.version for t in listed] == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]
    assert engine.served == len(tagged)
