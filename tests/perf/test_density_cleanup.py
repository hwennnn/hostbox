import importlib.util
from pathlib import Path

import pytest

DRIVER = Path(__file__).parents[2] / "docs/perf/docker-density/density.py"


@pytest.mark.parametrize(("fail", "refuse", "error", "made"), [
    (2, "-", OSError, 2), (None, "-", TimeoutError, 3), (-1, "m3", SystemExit, 3)])
def test_a_run_deletes_every_machine_it_made_and_says_how_each_went(
        monkeypatch, tmp_path, capsys, fail, refuse, error, made):
    """Sampling raises at fill step `fail`, else an exec times out once one machine
    spins, else the run ends with the DELETE of `refuse` answered 500."""
    spec = importlib.util.spec_from_file_location("density", DRIVER)
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)
    calls = []

    def call(method, path, body=None, headers=None):
        calls.append((method, path, (body or {}).get("argv", [""])[0]))
        if method == "DELETE":
            ok = not path.endswith(refuse)
            return (202, {"state": "succeeded"}) if ok else (500, None)
        if path.endswith("/exec"):
            return 200, {}
        return 202, {"state": "succeeded", "machineId": f"m{len(calls)}"}

    def both(n, machines):
        if n == fail:
            raise OSError("sampling failed")
        return {"dropped": {"meminfo": {"MemAvailable": 1 << 30}}}

    def execs(machines, rounds, busy=()):
        if busy and fail is None:
            raise TimeoutError("exec timed out")

    for name, stub in (("call", call), ("settle", lambda op: op), ("both", both),
                       ("execs", execs), ("sample", lambda n, m: {})):
        monkeypatch.setattr(d, name, stub)
    monkeypatch.setattr(d.os, "sync", lambda: None)
    monkeypatch.setattr(d.time, "sleep", lambda s: None)
    monkeypatch.setattr("sys.argv", ["d", str(tmp_path / "o"), "none", "3", "--busy"])
    with pytest.raises(error) as ended:
        d.main()
    deleted = [path for method, path, _ in calls if method == "DELETE"]
    assert deleted == [f"/v1/machines/m{i}" for i in range(1, made + 1)]
    assert ("hostbox-job" in [argv for *_, argv in calls]) == (fail != 2)
    said = capsys.readouterr().out
    assert "delete m1 succeeded" in said
    if error is SystemExit:
        assert ended.value.code == 1 and "delete m3 500" in said
