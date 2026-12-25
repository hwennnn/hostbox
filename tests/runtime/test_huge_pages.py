import json
from dataclasses import replace

import pytest

from hostbox.host import boot
from hostbox.runtime import base, huge_pages
from hostbox.runtime import firecracker as fc

SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 512, base.NoNetwork(), {}, False
)
GUEST = """\
aaaac0000000-aaaac0300000 r-xp 00000000 fd:01 4211   /firecracker
Size:               3072 kB
Rss:                2048 kB
AnonHugePages:         0 kB
ffff7fe00000-ffff9fe00000 ---p 00000000 00:00 0
Size:             524288 kB
Rss:                   0 kB
AnonHugePages:         0 kB
ffffa0000000-ffffc0000000 rw-p 00000000 00:00 0
Size:             524288 kB
Rss:              122880 kB
AnonHugePages:    118784 kB
"""
RESUMED = """\
ffffa0000000-ffffc0000000 rw-p 00000000 fd:01 99   /srv/jailer/firecracker/9/root/mem
Size:             524288 kB
Rss:              131072 kB
AnonHugePages:         0 kB
"""


@pytest.fixture
def thp(tmp_path, monkeypatch):
    path = tmp_path / "enabled"
    path.write_text("always [madvise] never\n")
    monkeypatch.setattr(huge_pages, "THP", path)
    return path


def test_every_boot_asks_for_transparent_huge_pages(thp):
    config = fc.vm_config(SPEC, "panic=1")["machine-config"]
    assert config == {"vcpu_count": 1, "mem_size_mib": 512, "huge_pages": "Transparent"}


def test_an_odd_size_or_a_kernel_without_them_boots_on_4k_pages(thp):
    odd = replace(SPEC, mem_mib=513)
    assert "huge_pages" not in fc.vm_config(odd, "panic=1")["machine-config"]
    thp.unlink()
    assert "huge_pages" not in fc.vm_config(SPEC, "panic=1")["machine-config"]


def test_the_installers_test_microvm_asks_for_them_too(thp, tmp_path, monkeypatch):
    def popen(argv, **_):
        raise OSError(open(argv[argv.index("--config-file") + 1]).read())

    monkeypatch.setattr(boot, "sha256", lambda path: "x")
    monkeypatch.setattr(boot.subprocess, "Popen", popen)
    names = ("firecracker", "jailer", "kernel", "rootfs")
    for name in names:
        (tmp_path / name).write_text("")
    vm = {n: {"file": n, "sha256": "x"} for n in names}
    said = boot.failure(type("R", (), {"folder": tmp_path, "vm": vm})())
    config = json.loads(said.removeprefix("firecracker did not start: "))
    assert config["machine-config"]["huge_pages"] == "Transparent"


def test_the_guest_region_is_the_largest_readable_mappings_up_to_its_size():
    assert huge_pages.guest_backing(GUEST, 512) == (118784 * 1024, 122880 * 1024)
    assert huge_pages.guest_backing("", 512) == (0, 0)


def test_the_runtime_reads_each_running_microvms_smaps(tmp_path, thp, monkeypatch):
    runtime = fc.FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    proc, slice_ = tmp_path / "proc", tmp_path / "slice"
    monkeypatch.setattr(fc, "PROC", proc)
    monkeypatch.setattr(fc, "SLICE", slice_)
    claims = tmp_path / "uids"
    claims.mkdir()
    monkeypatch.setattr(fc.uid_claims, "CLAIMS", claims)
    vms = ((7, "70", "ready", GUEST), (8, "80", "booting", GUEST),
           (9, "90", "ready", RESUMED), (6, "60", "ready", GUEST))  # fmt: skip
    for uid, pid, phase, smaps in vms:
        # uid 6 went to another install since its record was read: its VMM is theirs
        (claims / str(uid)).symlink_to("theirs" if uid == 6 else runtime.owner)
        vm = fc._Vm(f"i-{uid}", f"m-{uid}", uid, "r", {}, "2026-11-27T00:00:00+00:00",
                    phase, 512)  # fmt: skip
        runtime._save(vm)
        (slice_ / str(uid)).mkdir(parents=True)
        (slice_ / str(uid) / "cgroup.procs").write_text(f"{pid}\n")
        (proc / pid).mkdir(parents=True)
        (proc / pid / "smaps").write_text(smaps)
    assert runtime.huge_pages() == ("madvise", {
        "i-7": (118784 * 1024, 122880 * 1024), "i-9": (0, 131072 * 1024),
    })  # fmt: skip
    thp.write_text("always madvise [never]\n")
    assert runtime.huge_pages()[0] == "never"
    thp.unlink()
    assert runtime.huge_pages()[0] is None
