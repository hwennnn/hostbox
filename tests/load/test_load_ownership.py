import json
from functools import partial
from threading import Lock, Timer
from time import monotonic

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
        self.log, self.wait_ms = [], 0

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
            row["slotHeld"], row["runsAt"] = True, monotonic() + self.boot
            self.note("slot_granted", row["id"], {"waitMs": self.wait_ms})

    def waiting(self) -> list[dict]:
        return [r for r in self.rows.values() if not r["slotHeld"]]

    def settle(self, answer: dict, seconds=None) -> dict:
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
                if row["slotHeld"] and row.get("runsAt", 0) <= monotonic():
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
    """The pool says 8 slots but admits 4, and each grant takes 0.2 s to run."""
    remote = Remote(slots=8, boot=0.2)
    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", lambda: remote)
    monkeypatch.setattr(load, "ROUND_SECONDS", 3)
    began = monotonic()
    values = load.measure("queue", {"count": 8, "interactive": 2})["values"]
    assert monotonic() - began < 3
    assert values["errors"] == 0
    assert (values["interactive_passed"], values["batch_out_of_order"]) == (0, 0)
    assert values["interactive_wait_p95_ms"] < 150 > values["batch_wait_p95_ms"]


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
