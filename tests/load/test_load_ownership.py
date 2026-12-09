import json
from contextlib import nullcontext
from functools import partial
from threading import Event, Lock, Timer
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from hostbox.bench import load
from hostbox.client.client import HostboxError, made_here

QUICK = {
    "spike": {"count": 3, "seconds": 0.01},
    "churn": {"minutes": 0.001},
    "queue": {"count": 8, "interactive": 2},
}


class Remote:
    """A remote hostboxd with 4 slots, one held by someone else's machine whose
    name happens to start like the run's own."""

    def __init__(self, slots=4, boot=0.0) -> None:
        self.lock, self.made, self.deleted = Lock(), 0, []
        self.slots, self.boot = slots, boot
        theirs = {"id": "m_theirs", "name": "", "state": "running", "priority": "batch",
                  "slotHeld": True}  # fmt: skip
        self.rows = {"m_theirs": theirs}
        self.log, self.wait_ms, self.clock = [], 0, monotonic

    def note(self, kind: str, id: str, data: dict) -> None:
        self.log.append({"seq": len(self.log) + 1, "kind": kind, "machineId": id,
                         "data": data})  # fmt: skip

    def wait_events(self, after, machine, seconds) -> dict:
        with self.lock:
            start = len(self.log) if after is None else after
            return {"events": self.log[start:], "last": len(self.log)}

    def create(self, body: dict) -> dict:
        with self.lock:
            if not self.rows["m_theirs"]["name"]:
                self.rows["m_theirs"]["name"] = body["name"].rsplit("-", 1)[0] + "-x"
            self.made += 1
            id = f"m_{self.made}"
            kind = body.get("priority", "batch")
            row = {"id": id, "name": body["name"], "state": "starting",
                   "priority": kind, "template": {"digest": "d"},
                   "slotHeld": False}  # fmt: skip
            self.rows[id] = row
            self.note("machine_state", id, {"state": "creating"})
            self.note("slot_wanted", id, {})
            self.grant()
        return {"id": f"op_{id}", "machineId": id, "machine": row}

    def grant(self) -> None:
        """Memory admits 4 machines, whatever slot count the pool reports."""
        held = sum(r["slotHeld"] for r in self.rows.values())
        waiting = [r for r in self.waiting() if r["state"] == "starting"]
        waiting.sort(key=lambda r: r["priority"] != "interactive")
        for row in waiting[: 4 - held]:
            row["slotHeld"], row["runsAt"] = True, self.clock() + self.boot
            self.note("slot_granted", row["id"], {"waitMs": self.wait_ms})

    def waiting(self) -> list[dict]:
        return [r for r in self.rows.values() if not r["slotHeld"]]

    def wait(self, answer: dict, seconds=None) -> dict:
        return answer["machine"]

    def exec(self, machine: str, body: dict) -> dict:
        return {"exitCode": 0, "stdout": body["argv"][1]}

    def delete(self, machine: str, confirm: str, key=None) -> dict:
        with self.lock:
            self.deleted.append(machine)
            self.rows[machine] |= {"state": "deleted", "slotHeld": False}
            self.grant()
        return {"machine": self.rows[machine]}

    def machines(self, state=None, metadata=()) -> list[dict]:
        with self.lock:
            for row in self.rows.values():
                if row["slotHeld"] and row.get("runsAt", 0) <= self.clock():
                    row["state"] = "running"
            rows = [dict(r) for r in self.rows.values() if r["state"] != "deleted"]
        return [r for r in rows if state in (None, r["state"])]

    def host(self) -> dict:
        return {"runtime": {"kind": "remote"}, "pool": {"maxInstances": 4}}

    def pool(self) -> dict:
        orphans = {"instances24h": 2, "disks": 1}
        with self.lock:
            held = sum(r["slotHeld"] for r in self.rows.values())
            slots = {"held": held, "maxInstances": self.slots}
            kinds = [r["priority"] for r in self.waiting() if r["state"] == "starting"]
        queue = {kind: kinds.count(kind) for kind in ("interactive", "batch")}
        return {"orphans": orphans, "invariantViolations": 1, "slots": slots,
                "queue": queue, "disk": {"usedGiB": 1.0}}  # fmt: skip

    def healthz(self) -> dict:
        return {"service": "hostboxd", "status": "ok", "version": "9.9.9"}

    def reap(self) -> dict:
        return {}


@pytest.mark.parametrize("name", QUICK)
def test_a_run_never_deletes_or_counts_a_machine_it_did_not_create(monkeypatch, name):
    remote = Remote()
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", lambda: remote)
    run = load.measure(name, QUICK[name])
    assert "m_theirs" not in remote.deleted
    assert remote.rows["m_theirs"]["state"] == "running"
    values = run["values"]
    assert values["errors"] == values["orphans"] == values["invariant_violations"] == 0
    assert run["host"] == {"remote": True, "version": "9.9.9"}


class Dropping(Remote):
    """Refuses creates once two are made, then drops the connection after the
    test's samples: reap fails."""

    def create(self, body: dict) -> dict:
        if self.made >= 2:
            raise HostboxError(made_here("quota_exceeded", "quota", True), 429)
        return super().create(body)

    def reap(self) -> dict:
        if not self.made:
            return {}
        raise HostboxError(made_here("host_unavailable", "dropped", True))


STOPS = {"spike": "host_unavailable", "churn": "host_unavailable"}
STOPS["queue"] = "quota_exceeded"


@pytest.mark.parametrize("name", STOPS)
def test_a_run_that_stops_part_way_still_writes_what_it_took(
    monkeypatch, tmp_path, capsys, name
):
    remote = Dropping()
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", lambda: remote)
    pairs = [f"{k}={json.dumps(v)}" for k, v in QUICK[name].items()]
    assert load.main([name, *pairs, f"out={tmp_path}"]) == 1
    (file,) = tmp_path.glob(f"{name}-remote-*.json")
    run = json.loads(file.read_text())
    assert run["samples"] and run["values"]["errors"] >= 1
    assert STOPS[name] in run["stopped"]
    said = capsys.readouterr().out
    assert f"load: {name} errors " in said and f"load: {name} stopped " in said
    assert sorted(remote.deleted) == sorted(f"m_{i}" for i in range(1, 3))
    if name == "queue":
        assert [len(row) for row in run["samples"]] == [4, 4]


@pytest.fixture(autouse=True)
def no_wait_for_a_measurement(monkeypatch):
    monkeypatch.setattr(load, "DISK_SECONDS", 0)


def test_churn_reports_no_disk_growth_its_last_reading_cannot_prove(
    monkeypatch, tmp_path, capsys
):
    """This `/pool` names no time for its disk measurement, as an older one did."""
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", Remote)
    code = load.main(["churn", "minutes=0.001", f"out={tmp_path}"])
    (file,) = tmp_path.glob("churn-remote-*.json")
    assert json.loads(file.read_text())["values"]["disk_growth_gib"] is None
    said = capsys.readouterr().out
    assert "load: churn disk_growth_gib none against 0 unproven" in said
    assert code == (1 if " fail\n" in said else 0)


def test_spike_reads_each_create_s_queue_wait_from_its_grant_event(monkeypatch):
    remote = Remote()
    remote.wait_ms = 1234
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", lambda: remote)
    assert load.measure("spike", QUICK["spike"])["values"]["queue_wait_p95_ms"] == 1234


def test_queue_waits_only_for_what_the_pool_admits_and_not_for_its_own_pacing(
    monkeypatch,
):
    """The pool says 8 slots but admits 4, and each grant takes 0.2 s to run, on a
    clock that moves only when the test sleeps."""
    remote, now = Remote(slots=8, boot=0.2), [0.0]
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", lambda: remote)
    monkeypatch.setattr(load, "ROUND_SECONDS", 3)
    remote.clock = lambda: now[0]
    monkeypatch.setattr(load, "monotonic", remote.clock)
    monkeypatch.setattr(load, "sleep", lambda seconds: now.append(now.pop() + seconds))
    values = load.measure("queue", {"count": 8, "interactive": 2})["values"]
    assert now[0] < 3, f"it waited out a round: {now[0]:.2f} s"
    assert values["errors"] == 0
    assert (values["interactive_passed"], values["batch_out_of_order"]) == (0, 0)
    assert values["interactive_wait_p95_ms"] == 0 == values["batch_wait_p95_ms"]


def test_queue_on_a_full_shared_pool_waits_for_a_slot_someone_else_frees(monkeypatch):
    remote = Remote()
    for i in range(3):
        remote.rows[f"m_other{i}"] = {"id": f"m_other{i}", "name": "theirs",
                                      "state": "running", "priority": "batch",
                                      "slotHeld": True}  # fmt: skip
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", lambda: remote)
    monkeypatch.setattr(load, "ROUND_SECONDS", 3)
    Timer(0.1, remote.delete, ("m_other0", "m_other0")).start()
    values = load.measure("queue", {"count": 8, "interactive": 2})["values"]
    assert values["errors"] == 0
    assert (values["interactive_passed"], values["batch_out_of_order"]) == (0, 0)


class Fifo(Remote):
    """Grants in arrival order, interactive or not, and logs no grant."""

    def grant(self) -> None:
        held = sum(r["slotHeld"] for r in self.rows.values())
        for row in [r for r in self.waiting() if r["state"] == "starting"][: 4 - held]:
            row["slotHeld"], row["runsAt"] = True, monotonic()


class Ungranted(Remote):
    def note(self, kind: str, id: str, data: dict) -> None:
        if (kind, id) != ("slot_granted", "m_1"):
            super().note(kind, id, data)


@pytest.mark.parametrize(
    ("remote", "name", "why"),
    [
        (Fifo, "queue", "slot_granted missing for 8 of 8 machines that ran"),
        (Ungranted, "spike", "2 grants logged for 3 creates"),
    ],
)
def test_a_grant_a_machine_had_but_the_log_lacks_leaves_its_measures_unproven(
    monkeypatch, remote, name, why
):
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", remote)
    monkeypatch.setattr(load, "ROUND_SECONDS", 3)
    run = load.measure(name, QUICK[name])
    assert run["values"]["errors"] == 0
    assert run["unproven"] and set(run["unproven"].values()) == {why}
    assert [run["values"][k] for k in run["unproven"]] == [None] * len(run["unproven"])


class Measured(Remote):
    """Its disk reading is 10 GiB from long ago until a reap measures, if one can,
    and 1 GiB measured after the deletes once they end."""

    def __init__(self, fresh=False, stamp=True) -> None:
        super().__init__()
        self.fresh, self.stamp, self.reaped = fresh, stamp, False

    def reap(self) -> dict:
        self.reaped = self.fresh
        return {}

    def delete(self, machine: str, confirm: str, key=None) -> dict:
        at = "2026-11-12T00:00:05Z" if self.stamp else None
        row = super().delete(machine, confirm)["machine"]
        return {"machine": row | {"updatedAt": at}}

    def pool(self) -> dict:
        at, used = ("2026-11-12T00:00:01Z", 0) if self.reaped else ("2026-11-11", 10)
        if self.deleted:
            at, used = "2026-11-12T00:00:09Z", 1.0
        return super().pool() | {"disk": {"usedGiB": used, "measuredAt": at}}


@pytest.mark.parametrize(
    ("fresh", "stamp", "grew", "why"),
    [
        (False, True, None, "no measurement began after the run began in 0 s"),
        (True, False, None, "a delete did not say when it ended"),
        (True, True, 1.0, None),
    ],
)
def test_churn_measures_disk_growth_only_between_two_fresh_readings(
    monkeypatch, fresh, stamp, grew, why
):
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", partial(Measured, fresh, stamp))
    monkeypatch.setattr(load, "sleep", lambda _: None)
    run = load.measure("churn", QUICK["churn"])
    assert run["values"]["disk_growth_gib"] == grew
    assert run["unproven"].get("disk_growth_gib") == why


class Owned(Remote):
    """The run's own hostboxd, which it kills and starts, and its runtime's list."""

    def __init__(self) -> None:
        super().__init__()
        self.url, self.lost, self.kills = "http://127.0.0.1:1", [], 0
        self.armed, self.cut = Event(), Event()

    def host(self) -> dict:
        return {"runtime": {"kind": "fake"}, "pool": {}, "installId": "in_1"}

    def wait(self, answer: dict, seconds=None) -> dict:
        return self.machine(answer.get("machineId") or answer["machine"]["id"])

    def machine(self, machine: str) -> dict:
        self.machines()
        return dict(self.rows[machine])

    def operations(self, machine=None, state=None) -> list[dict]:
        rows = [r for r in self.machines() if r["state"] == "starting"]
        rows = [r for r in rows if state != "running"]
        return [{"machineId": r["id"], "type": "create", "state": "queued",
                 "phase": "waiting_for_slot"} for r in rows]  # fmt: skip

    def kill(self) -> None:
        self.kills += 1

    start = stop = lambda self: None

    def exec(self, machine: str, body: dict) -> dict:
        """Its exec blocks once armed, until the run kills its instance."""
        if body["argv"][0] == "cat":
            return {"exitCode": 0 if self.armed.is_set() else 1}
        self.armed.set()
        return {"exitCode": 137 if self.cut.wait(1) else 124}

    def lose(self, instances: list[str]) -> None:
        self.lost += instances
        self.cut.set()
        for id in [i[2:] for i in instances]:
            self.rows[id] |= {"state": "stopped", "slotHeld": False, "lost": True,
                              "lastError": {"code": "instance_lost"}}  # fmt: skip

    async def list_instances(self) -> list:
        rows = [r for r in self.rows.values() if r["slotHeld"] or r.get("kept")]
        return [SimpleNamespace(instance_id=f"i_{r['id']}", machine_id=r["id"])
                for r in rows if not r.get("lost")]  # fmt: skip


class LosesASlot(Owned):
    def start(self) -> None:
        mine = [r for r in self.machines() if r["id"] != "m_theirs" and r["slotHeld"]]
        self.rows[mine[0]["id"]] |= {"slotHeld": False, "kept": True}


class LeavesAnOperation(Owned):
    def operations(self, machine=None, state=None) -> list[dict]:
        stuck = {"machineId": "m_1", "type": "create", "state": "running",
                 "phase": "launching"}  # fmt: skip
        return super().operations(machine, state) + [stuck] * self.kills


class StaysRunning(Owned):
    def lose(self, instances: list[str]) -> None:
        self.lost += instances
        for id in [i[2:] for i in instances]:
            self.rows[id]["lost"] = True


class StaysQueued(Owned):
    """From the second restart, m_8's create stays queued for a slot, granted or not."""

    def operations(self, machine=None, state=None) -> list[dict]:
        ops = super().operations(machine, state)
        stuck = {"machineId": "m_8", "type": "create", "state": "queued",
                 "phase": "waiting_for_slot"}  # fmt: skip
        late = self.kills >= 2 and state != "running" and stuck not in ops
        return ops + [stuck] if late else ops


class NeverGranted(Owned):
    """m_4's create waits for a slot for ever, however many are free."""

    def waiting(self) -> list[dict]:
        return [r for r in super().waiting() if r["id"] != "m_4"]


class EndsAtOnce(Owned):
    """Its exec ends at once, as a command the runtime lacks does."""

    def exec(self, machine: str, body: dict) -> dict:
        return {"exitCode": 127}


class FailsAfterRestart(Owned):
    """At the first restart m_1 fails to start and gives its slot to m_4. The next
    round deletes m_1."""

    def start(self) -> None:
        if self.kills == 1:
            self.rows["m_1"] |= {"state": "error", "slotHeld": False,
                                 "lastError": {"code": "start_failed"}}  # fmt: skip
            self.grant()


def owning(monkeypatch, stand_in: Owned) -> Owned:
    monkeypatch.delenv("HOSTBOX_URL", raising=False)
    monkeypatch.setattr(load, "own_hostboxd", lambda _: nullcontext((stand_in, None)))
    monkeypatch.setattr(load, "Daemon", lambda *_: stand_in)
    monkeypatch.setattr(load, "runtime_view", lambda *_: lambda: stand_in)
    monkeypatch.setattr(load, "lose", lambda daemon, _, ids: daemon.lose(ids))
    monkeypatch.setattr(load, "host_facts", lambda: {"cpus": 1})
    monkeypatch.setattr(load, "ROUND_SECONDS", 0.3)
    return stand_in


CRASHES = {"kill-api": {"kills": 2, "count": 4}, "lose-instances": {"count": 2}}


@pytest.mark.parametrize("name", CRASHES)
def test_a_crash_run_kills_and_counts_only_what_it_made(monkeypatch, name):
    owned = owning(monkeypatch, Owned())
    run = load.measure(name, CRASHES[name])
    assert "m_theirs" not in owned.deleted and "i_m_theirs" not in owned.lost
    assert owned.rows["m_theirs"]["state"] == "running"
    if name == "lose-instances":
        assert sorted(owned.lost) == ["i_m_1", "i_m_2"]
    else:
        assert owned.kills == 2 and owned.lost == []
        assert all(k["inFlight"] for k in run["samples"]["kills"])
    values = run["values"]
    assert values["unexplained"] == values["errors"] == 0, run
    assert None not in values.values(), run


@pytest.mark.parametrize(
    ("stand_in", "name", "failed"),
    [
        (LosesASlot, "kill-api", "unconverged 4 against 0 fail"),
        (LeavesAnOperation, "kill-api", "unconverged 4 against 0 fail"),
        (StaysRunning, "lose-instances", "unexplained 2 against 0 fail"),
    ],
)
def test_a_crash_run_fails_on_what_hostboxd_got_wrong_after(
    monkeypatch, tmp_path, capsys, stand_in, name, failed
):
    owning(monkeypatch, stand_in())
    pairs = [f"{k}={v}" for k, v in CRASHES[name].items()]
    assert load.main([name, *pairs, f"out={tmp_path}"]) == 1
    said = capsys.readouterr().out
    assert f"load: {name} {failed}\n" in said
    measure = "converge_ms" if name == "kill-api" else "instance_lost_ms"
    assert f"load: {name} {measure} none against" in said


@pytest.mark.parametrize(
    ("stand_in", "failed"),
    [
        (StaysQueued, "unconverged 1"),
        (FailsAfterRestart, "errors 1"),
        (NeverGranted, "unexplained 1"),
    ],
)
def test_kill_api_keeps_a_fault_it_saw_until_the_verdict(
    monkeypatch, tmp_path, capsys, stand_in, failed
):
    owned = owning(monkeypatch, stand_in())
    pairs = [f"{k}={v}" for k, v in CRASHES["kill-api"].items()]
    assert load.main(["kill-api", *pairs, f"out={tmp_path}"]) == 1
    assert f"load: kill-api {failed} against 0 fail\n" in capsys.readouterr().out
    assert "m_1" in owned.deleted


@pytest.mark.parametrize(
    ("stand_in", "exec"),
    [
        (Owned, "running at the kill, then exit 137"),
        (EndsAtOnce, "not exercised: ended before the kill: exit 127"),
    ],
)
def test_lose_instances_says_whether_its_exec_was_running_at_the_kill(
    monkeypatch, stand_in, exec
):
    owning(monkeypatch, stand_in())
    run = load.measure("lose-instances", CRASHES["lose-instances"])
    assert run["samples"]["exec"] == exec


@pytest.mark.parametrize("name", CRASHES)
def test_a_crash_run_refuses_a_hostboxd_it_did_not_start(monkeypatch, name):
    remote = Remote()
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", lambda: remote)
    with pytest.raises(SystemExit, match=f"load: {name} .*HOSTBOX_URL"):
        load.measure(name, CRASHES[name])
    assert remote.made == 0 and remote.deleted == []


def test_kill_api_times_until_no_operation_is_active(monkeypatch):
    """A create that waited for a slot runs after hostboxd first converges: the time
    it takes to run is in the measure, and not beside it."""

    class SlowToRun(Owned):
        def start(self) -> None:
            self.boot = 0.15

    owning(monkeypatch, SlowToRun())
    run = load.measure("kill-api", {"kills": 1, "count": 4})
    kill = run["samples"]["kills"][0]
    assert kill["idleMs"] >= kill["convergedMs"] + kill["paidMs"] >= 150
    assert run["values"]["converge_ms"] == kill["idleMs"]


def test_an_exec_that_ends_while_the_runtime_is_listed_was_not_running_at_the_kill(
    monkeypatch,
):
    class SlowToList(Owned):
        async def list_instances(self) -> list:
            sleep(1.1)
            return await super().list_instances()

    owning(monkeypatch, SlowToList())
    run = load.measure("lose-instances", CRASHES["lose-instances"])
    assert run["samples"]["exec"] == "not exercised: ended before the kill: exit 124"
