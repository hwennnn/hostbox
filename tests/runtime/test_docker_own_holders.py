import asyncio
from unittest.mock import Mock

import pytest
from test_docker_reclaim import NEW, OLD, Engine, dev

from hostbox.runtime import base
from hostbox.runtime.docker import HOLD, INSTALL, TEMPLATE, DockerRuntime


def install(engine, install_id, calls=None):
    async def request(method, path, body=None, **kw):
        if calls is not None:
            calls.append((method, path.split("?name=")[-1].split("?")[0]))
        return await engine.request(method, path, body, **kw)

    runtime = DockerRuntime(install_id, Mock(request=request), holding=bool)
    asyncio.run(runtime.hold_templates())
    return runtime


def held(engine, install_id, *versions):
    found = {n for n, c in engine.containers.items()
             if HOLD in c["Labels"] and c["Labels"].get(INSTALL) == install_id}
    return found == {f"hostbox-hold-{install_id}-dev-{v}" for v in versions}


def unlabelled(engine, *versions):
    for v in versions:
        engine.run(f"hostbox-hold-dev-{v}", engine.find(f"hostbox-template-dev:{v}")[
            "Id"], {HOLD: "dev", TEMPLATE: "dev"})  # fmt: skip
    return {f"hostbox-hold-dev-{v}" for v in versions}


def test_two_installs_on_one_engine_each_hold_and_release_only_their_own():
    engine = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest"))
    ours, theirs = install(engine, "ours"), install(engine, "theirs")
    assert held(engine, "ours", OLD, NEW) and held(engine, "theirs", OLD, NEW)
    engine.containers.pop(f"hostbox-hold-theirs-dev-{OLD}")  # a prune took it
    asyncio.run(ours.hold_templates())
    assert held(engine, "theirs", NEW)  # the one it lost is its own to make again
    asyncio.run(theirs.hold_templates())
    engine.find(f"hostbox-template-dev:{OLD}")["RepoTags"] = []  # untagged by hand
    asyncio.run(ours.hold_templates())
    assert held(engine, "ours", NEW) and held(engine, "theirs", OLD, NEW)
    asyncio.run(theirs.hold_templates())
    assert held(engine, "theirs", NEW)


def test_a_version_another_install_holds_is_kept_and_says_so():
    engine = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest"))
    ours, _ = install(engine, "ours"), install(engine, "theirs")
    old = engine.images[0]["Id"]
    with pytest.raises(base.RuntimeUnavailable, match="another install's container"):
        asyncio.run(ours.remove_template("dev", old))
    assert held(engine, "ours", OLD, NEW) and held(engine, "theirs", OLD, NEW)
    engine.containers.pop(f"hostbox-hold-theirs-dev-{OLD}")  # that install purged
    assert asyncio.run(ours.remove_template("dev", old)) > 0
    assert held(engine, "ours", NEW) and held(engine, "theirs", NEW)


def test_an_unlabelled_holder_is_never_removed_and_gc_names_it():
    """It may be another install's: nothing on the engine proves it is not."""
    engine, calls = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest")), []
    legacy = unlabelled(engine, OLD, NEW)
    ours = install(engine, "ours", calls)
    assert held(engine, "ours", OLD, NEW) and legacy <= set(engine.containers)
    asyncio.run(ours.hold_templates())
    assert not [call for call in calls if call[0] == "DELETE"]
    old = engine.images[0]["Id"]
    with pytest.raises(base.RuntimeUnavailable) as kept:
        asyncio.run(ours.remove_template("dev", old))
    assert f"if no other install needs it: docker rm hostbox-hold-dev-{OLD}" in str(
        kept.value
    )
    assert legacy <= set(engine.containers) and len(engine.images) == 2
    engine.containers.pop(f"hostbox-hold-dev-{OLD}")  # the owner removed it
    assert asyncio.run(ours.remove_template("dev", old)) > 0
    assert held(engine, "ours", NEW) and f"hostbox-hold-dev-{NEW}" in engine.containers


def test_an_unlabelled_holder_of_a_version_from_before_this_install_stays():
    """The older install may have no machine, snapshot, or network left to show."""
    engine = Engine(dev(OLD, OLD, "latest"))
    legacy = unlabelled(engine, OLD)
    before = frozenset([engine.images[0]["Id"]])
    runtime = DockerRuntime("new", Mock(request=engine.request), holding=bool,
                            before=before)  # fmt: skip
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == legacy


def test_the_pass_counts_the_unlabelled_holders_it_listed():
    engine, calls = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest")), []
    assert install(engine, "ours").older_holders == []
    legacy = unlabelled(engine, OLD, NEW)
    ours = install(engine, "ours", calls)
    assert ours.older_holders == sorted(legacy)
    asked = [c for c in calls if c[0] == "GET" and c[1] == "/containers/json"]
    assert len(asked) == 1  # the listing the pass makes anyway
