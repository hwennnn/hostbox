"""A version names one build: another build of a version already unpacked is
refused before anything changes, and the same bits, or a folder an install left
unfinished, are not."""

import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS, PROXY_FILE, release_at, tree

from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.plan import Refused

WHEEL = "wheels/hostbox-{}-py3-none-any.whl"
INSTALLED = "lib/python3.13/site-packages/hostbox-{}.dist-info/RECORD"
RERUN = replace(FACTS, install_id="x", port_holder="hostboxd")


def ways(version):
    home = f"/opt/hostbox/{version}"
    return (
        f"a different build of {version} is already unpacked at .*{home}: one "
        "version is one build. Build this one under a new version and run hostbox "
        "host upgrade --from it, or hostbox host uninstall first, which keeps the data"
    )


def build(folder, version="0.1.0", image=b"image", code=b"print('one')"):
    """A release whose hostbox wheel holds `code`, as uv_build lists it in RECORD."""
    release = release_at(folder, version, (image.hex() * 12)[:12], image)
    dist = f"hostbox-{version}.dist-info"
    record = f"hostbox/__init__.py,sha256={code.hex()},{len(code)}\n{dist}/RECORD,,\n"
    with zipfile.ZipFile(folder / WHEEL.format(version), "w") as wheel:
        wheel.writestr("hostbox/__init__.py", code)
        wheel.writestr("hostbox/egress/Dockerfile", PROXY_FILE)
        wheel.writestr(f"{dist}/RECORD", record)
    return release


@pytest.fixture
def uv(box, machine):
    """uv installs the wheel's files and writes RECORD with lines of its own."""

    def run(argv):
        if str(argv[0]).endswith("/uv") and argv[1:3] == ("pip", "install"):
            home = argv[argv.index("--python") + 1].removesuffix("/bin/python")
            wheels = argv[argv.index("--find-links") + 1]
            wheel = next(Path(wheels).glob("hostbox-*.whl"))
            version = wheel.name.split("-")[1]
            with zipfile.ZipFile(wheel) as zipped:
                record = zipped.read(f"hostbox-{version}.dist-info/RECORD").decode()
            installed = Path(home) / INSTALLED.format(version)
            installed.parent.mkdir(parents=True, exist_ok=True)
            dist = installed.parent.name
            uv_own = f"../../../bin/hostbox,sha256=abc,10\n{dist}/INSTALLER,,\n"
            installed.write_text(record + uv_own)
        return machine(argv)

    return replace(box, run=run)


@pytest.mark.parametrize("differs", ["template", "code"])
def test_another_build_of_the_installed_version_is_refused_before_any_change(
    uv, machine, tmp_path, differs
):
    host.install(uv, build(tmp_path / "first"), FACTS)
    other = (
        build(tmp_path / "other", image=b"other image")
        if differs == "template"
        else build(tmp_path / "other", code=b"print('two')")
    )
    before, machine.calls = tree(machine.root), []
    with pytest.raises(Refused, match=ways("0.1.0")):
        host.install(uv, other, RERUN)
    assert tree(machine.root) == before and machine.changing() == []


def test_a_rerun_of_the_same_bits_from_another_folder_changes_nothing(
    uv, machine, tmp_path
):
    host.install(uv, build(tmp_path / "first"), FACTS)
    before, machine.calls = tree(machine.root), []
    host.install(uv, build(tmp_path / "again"), RERUN)
    assert tree(machine.root) == before and machine.changing() == []


def test_a_first_install_that_died_unpacking_is_mended_by_another_build(
    uv, machine, tmp_path
):
    def dying(argv):
        if str(argv[0]).endswith("/uv") and argv[1] == "pip":
            raise Failed("no space left on device")
        return uv.run(argv)

    with pytest.raises(Failed):
        host.install(replace(uv, run=dying), build(tmp_path / "first"), FACTS)
    second = {"image": b"other image", "code": b"print('two')"}
    host.install(uv, build(tmp_path / "other", **second), FACTS)
    home = machine.root / "opt/hostbox/0.1.0"
    assert (home / "release/templates/base.tar").read_bytes() == b"other image"
    installed = (home / INSTALLED.format("0.1.0")).read_text()
    assert b"print('two')".hex() in installed
    host.install(uv, build(tmp_path / "again", **second), RERUN)


def test_an_upgrade_to_another_build_of_a_version_rolled_back_from_is_refused(
    uv, machine, tmp_path
):
    host.install(uv, build(tmp_path / "first"), FACTS)
    newer = build(tmp_path / "newer", "0.2.0", b"new image")
    host.upgrade(uv, newer, FACTS)
    host.rollback(uv)
    other = build(tmp_path / "other", "0.2.0", b"new image", b"print('two')")
    before, machine.calls = tree(machine.root), []
    with pytest.raises(Refused, match=ways("0.2.0")):
        host.upgrade(uv, other, FACTS)
    with pytest.raises(Refused, match=ways("0.2.0")):
        host.install(uv, other, RERUN)
    assert tree(machine.root) == before and machine.changing() == []
    host.upgrade(uv, build(tmp_path / "same", "0.2.0", b"new image"), FACTS)
    assert host.installed_version(uv) == "0.2.0"
