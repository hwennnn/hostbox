import importlib.util
import json
import shutil
import struct
import subprocess
import sys
import time
import urllib.request
from types import SimpleNamespace

import pytest
from repo_docs import ROOT

SPEC = importlib.util.spec_from_file_location("cost", ROOT / "scripts/desktop-cost.py")
COST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COST)
FILES = {"memory.current": "1048576", "memory.peak": "2097152", "memory.events":
         "oom_kill 1\n", "memory.stat": "anon 1048576\nfile 262144\nshmem 0\n",
         "cpu.stat": "usage_usec 1500000", "cgroup.procs": "7\n8\n9\n10"}  # fmt: skip
CHROMIUM = b"/usr/lib/chromium/chromium --type=renderer --lang=en-US\0\0"
NET = ("Inter-|   Receive\n face |bytes packets\n    lo: 999 1 0 0 0 0 0 0 999 1\n"
       " tap0: 100 2 0 0 0 0 0 0 40 1 0 0 0 0 0 0\n  eth1:5 1 0 0 0 0 0 0 2 1\n")


def test_a_sample_sums_pss_by_part_and_rest_gives_cpu_a_minute(tmp_path):
    scope, proc = tmp_path / "scope", tmp_path / "proc"
    scope.mkdir()
    for name, text in FILES.items():
        (scope / name).write_text(text)
    for pid, argv in ("7", CHROMIUM), ("8", CHROMIUM), ("9", b"Xvnc\0:0\0"):  # 10 ended
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(argv)
        (proc / pid / "smaps_rollup").write_text(f"Rss: 1 kB\nPss: {pid}00 kB\n")
        (proc / pid / "net").mkdir()
        (proc / pid / "net" / "dev").write_text(NET)
    got = COST.cgroup(scope, proc)
    want = {"currentMiB": 1, "peakMiB": 2, "anonMiB": 1, "oomKill": 1, "cpuUsec": 15e5,
            "net": [105, 42]}  # fmt: skip
    assert {k: got[k] for k in want} == want
    assert got["pssKiB"] == {"Xvnc": {"procs": 1, "kib": 900},
                             "chromium-renderer": {"procs": 2, "kib": 1500}}
    later = [got | {"at": got["at"] + 60 * k, "cpuUsec": u, "currentMiB": m, "net":
                    [105 + 600 * k, 42], "viewerBytes": 4096016 + 10 * k}
             for k, u, m in ((1, 3e6, 3), (2, 3.5e6, 2))]  # fmt: skip
    rest = COST.rest([got | {"viewerBytes": 4096016}, *later])
    want = {"currentMiB": 2, "minutes": 2, "pssMiB": 2.3, "cpuSecondsPerMinute": 1,
            "netBytesPerMinute": 600, "viewerBytesPerMinute": 10}
    assert {k: rest[k] for k in want} == want


def test_a_microvm_is_found_by_its_record_and_its_disk_and_image_counted(tmp_path):
    install = tmp_path / "installs" / "i1"
    for folder in "instances", "disks", "images/m1":
        (install / folder).mkdir(parents=True)
    for machine, uid in ("m0", 7), ("m1", 9):
        record = {"machine_id": machine, "uid": uid, "phase": "suspended"}
        (install / "instances" / f"i-{machine}.json").write_text(json.dumps(record))
    with (install / "disks" / "m1.ext4").open("wb") as disk:
        disk.truncate(2**30)  # sparse: what it holds is what it wrote
        disk.write(b"x" * 8192)
    (install / "images" / "m1" / "mem").write_bytes(b"y" * 3 * 4096)
    (install / "disks" / "m0.ext4").write_bytes(b"z" * 4096)
    assert COST.scope_of("m1", tmp_path) == COST.CG / "hostbox.slice" / "9"
    assert 8192 + 3 * 4096 <= COST.held("m1", tmp_path) < 2**20


def test_the_guest_serves_the_pages_the_readme_says_and_a_heavy_one_paints(tmp_path):
    (tmp_path / "pages.py").write_text(COST.PAGES)
    server = subprocess.Popen([sys.executable, "pages.py"], cwd=tmp_path)
    try:
        while not (port := tmp_path / "pages.port").exists():
            time.sleep(0.05)
        base = f"http://127.0.0.1:{port.read_text()}"
        page = {p: urllib.request.urlopen(base + p, timeout=10).read().decode()
                for p in ("/", "/plain", "/form", "/anim", "/heavy?n=3", "/big.js?n=3")}
    finally:
        server.terminate()
        server.wait()
    assert page["/"].count("target=_blank rel=noopener>heavy") == 19
    assert page["/heavy?n=3"].count("<canvas width=1280 height=800>") == 6
    assert page["/heavy?n=3"].count("<tr>") == 2000 and "js?n=3" in page["/heavy?n=3"]
    assert 3_000_000 < len(page["/big.js?n=3"]) < 4_000_000
    assert "aria-label=Note" in page["/form"] and "Frame" in page["/anim"]
    if (node := shutil.which("node")) is None:
        pytest.skip("needs node, to run the heavy page's script")
    canvas = ("{getContext:()=>({createImageData:(w,h)=>({data:new Uint8ClampedArray("
              "w*h*4)}),putImageData:m=>painted.push(m.data.subarray(-4096).some(v=>v))})}")
    page = ("const painted=[];globalThis.document={title:'heavy 3',querySelectorAll:()"
            f"=>Array.from({{length:6}},()=>({canvas}))}};try{{{page['/big.js?n=3']}}}"
            "catch(e){painted.push(String(e))}"
            "console.log(JSON.stringify([painted,document.title]))")
    ran = subprocess.run([node, "-"], input=page, capture_output=True, text=True)
    assert json.loads(ran.stdout) == [[True] * 6, "heavy 3 painted 6"]


CREATED, FAILED = {"id": "c", "machineId": "m"}, {"state": "failed", "error": {"a": 1}}


@pytest.mark.parametrize("answers, said", [
    ({"POST /v1/machines": [ConnectionResetError(), CREATED | {"state": "queued"}],
      "GET /v1/pool": {"slots": 0},
      "GET /v1/operations/c": TimeoutError("timed out"),
      "DELETE /v1/machines/m": {"state": "succeeded"}}, ["run: timed out"]),
    ({"POST /v1/machines": CREATED | {"state": "succeeded"}, "GET /v1/pool": OSError(),
      "POST /v1/machines/m/desktop": COST.Refused({"status": 503}),
      "DELETE /v1/machines/m": {"id": "d", "state": "running"},
      "GET /v1/operations/d": FAILED},
     ["run: {'status': 503}", "diagnose: ", "delete: {'a': 1}"])])
def test_whatever_fails_the_machine_is_deleted_and_a_failed_delete_said(
        answers, said, monkeypatch, tmp_path):  # fmt: skip
    calls, keys = [], set()

    def call(method, path, body=None, key=None):
        calls.append(f"{method} {path.split('?')[0]}")
        keys.add(key) if path == "/v1/machines" else None
        answer = answers[calls[-1]]
        if isinstance(answer := answer.pop(0) if isinstance(answer, list) else answer,
                      Exception):  # fmt: skip
            raise answer
        return answer

    run = SimpleNamespace(run=lambda *a, **k: SimpleNamespace(stdout=""))
    for name, value in (("call", call), ("DROP", tmp_path / "drop"),
                        ("subprocess", run), ("meminfo", dict)):  # fmt: skip
        monkeypatch.setattr(COST, name, value)
    out = {"started": 0, "errors": []}
    args = SimpleNamespace(case="idle", template="t", mem_mib=0, keep=0, allow=None)
    COST.measure(args, out)
    assert out["machine"] == "m" and "DELETE /v1/machines/m" in calls
    assert len(keys) == 1 and None not in keys, "a lost answer, asked again by key"
    assert [e["said"] for e in out["errors"]] == said


def test_the_viewer_counts_an_update_only_once_it_has_come_whole():
    rect = struct.pack(">HHHHi", 0, 0, 2, 1, 0) + bytes(8)
    update = b"\x00\x00" + struct.pack(">H", 2) + rect + rect
    updates = COST.Updates()
    for byte in (b"\x02", *(update[i:i + 5] for i in range(0, len(update), 5))):
        assert updates.done == 0
        updates.feed(byte)
    assert updates.done == 1 and not updates.held
    updates.feed(b"\x00\x00\x00\x00" + b"\x03\x00\x00\x00" + struct.pack(">I", 2))
    assert updates.done == 2 and len(updates.held) == 8
    updates.feed(b"hi")
    assert updates.done == 2 and not updates.held


def test_a_counter_that_went_back_gives_no_rate():
    def at(t, rx):
        return {"at": t, "cpuUsec": 0, "peakMiB": 0, "currentMiB": 0, "anonMiB": 0,
                "fileMiB": 0, "shmemMiB": 0, "net": [rx, 0], "pssKiB": {}}

    assert COST.rest([at(0, 100), at(60, 160)])["netBytesPerMinute"] == 60
    assert COST.rest([at(0, 2**64 - 10), at(60, 10)])["netBytesPerMinute"] is None
    went_back = at(60, 10) | {"net": [10, 300]}  # less received, more sent
    assert COST.rest([at(0, 100) | {"net": [100, 100]}, went_back])[
        "netBytesPerMinute"] is None


def test_resumed_reports_the_images_blocks_and_each_resumes_hash(
        monkeypatch, tmp_path):  # fmt: skip
    """The image's held bytes are its blocks, beside its files' sizes, and a resume
    whose tmpfs file hashes otherwise is an error of the run."""
    image = tmp_path / "installs/ours/images/m"
    image.mkdir(parents=True)
    with open(image / "mem", "wb") as mem:
        mem.truncate(2**30)
        mem.write(b"touched")
    hashes, done = iter(["a1", "a1", "b2"]), {"state": "succeeded"}

    def call(method, path, body=None, key=None):
        if path.endswith("/exec"):
            return {"stdout": f"{next(hashes)}  /dev/shm/mark\n"}
        return {"tabs": ["t1"]} if path.endswith("/snapshot") else done

    for name, value in (("call", call), ("LIB", tmp_path), ("up", lambda *a: ["m"]),
                        ("open_pages", lambda *a: None)):  # fmt: skip
        monkeypatch.setattr(COST, name, value)
    monkeypatch.setattr(COST.time, "sleep", lambda s: None)
    out = {"errors": []}
    COST.resumed(SimpleNamespace(), out)
    first, second = out["rounds"]
    assert first["sizeBytes"] == 2**30 and 0 < first["heldBytes"] < 2**20
    assert (first["mark"], second["mark"]) == ("a1", "b2")
    assert [e["said"] for e in out["errors"]] == ["the memory changed"]
