import importlib.util
import json
import shutil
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


def test_a_sample_sums_pss_by_part_and_rest_gives_cpu_a_minute(tmp_path):
    scope, proc = tmp_path / "scope", tmp_path / "proc"
    scope.mkdir()
    for name, text in FILES.items():
        (scope / name).write_text(text)
    for pid, argv in ("7", CHROMIUM), ("8", CHROMIUM), ("9", b"Xvnc\0:0\0"):  # 10 ended
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(argv)
        (proc / pid / "smaps_rollup").write_text(f"Rss: 1 kB\nPss: {pid}00 kB\n")
    got = COST.cgroup(scope, proc)
    want = {"currentMiB": 1, "peakMiB": 2, "anonMiB": 1, "oomKill": 1, "cpuUsec": 15e5}
    assert {k: got[k] for k in want} == want
    assert got["pssKiB"] == {"Xvnc": {"procs": 1, "kib": 900},
                             "chromium-renderer": {"procs": 2, "kib": 1500}}
    later = [got | {"at": got["at"] + 60 * k, "cpuUsec": u, "currentMiB": m}
             for k, u, m in ((1, 3e6, 3), (2, 3.5e6, 2))]  # fmt: skip
    rest = COST.rest([got, *later])
    want = {"currentMiB": 2, "minutes": 2, "pssMiB": 2.3, "cpuSecondsPerMinute": 1}
    assert {k: rest[k] for k in want} == want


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
    COST.measure(SimpleNamespace(case="idle", template="t", mem_mib=0, keep=0), out)
    assert out["machine"] == "m" and "DELETE /v1/machines/m" in calls
    assert len(keys) == 1 and None not in keys, "a lost answer, asked again by key"
    assert [e["said"] for e in out["errors"]] == said
