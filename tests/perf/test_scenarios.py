import pytest

from hostbox.bench.report import Sample, summarize
from hostbox.bench.scenarios import (
    burst,
    create_exec,
    exec_,
    one_create,
    one_exec,
    resume,
    running,
    split,
    start_exec,
    warmed,
)
from hostbox.bench.sides import Clock, Hostbox, WrongWork, check


class Side:
    name = "hostbox"

    def __init__(self, said=None, left=0):
        self.said, self.held, self.deleted, self.gone = said, left, 0, None

    def create(self, clock, nonce):
        clock.mark("accept")
        return "m"

    def run(self, machine, nonce):
        check(0, self.said or nonce, nonce)

    def start(self, machine, clock):
        clock.mark("accept")
        return "started"

    def stop(self, machine):
        pass

    def suspend(self, machine):
        return 7

    def resume(self, machine, clock):
        return self.start(machine, clock)

    def delete(self, machine):
        self.deleted += 1
        self.gone = machine

    def left(self, machine):
        return self.held


class WontDelete(Side):
    def delete(self, machine):
        raise WrongWork("delete refused")


@pytest.fixture
def timed_side(monkeypatch):
    """Advance time only when the machine does work, including cleanup."""
    class Timed(Side):
        now = 0
        exec_seconds = 2

        def create(self, clock, nonce):
            self.now += 1
            return super().create(clock, nonce)

        def run(self, machine, nonce):
            self.now += self.exec_seconds
            self.exec_seconds = 16
            super().run(machine, nonce)

        def delete(self, machine):
            self.now += 4
            super().delete(machine)

        def suspend(self, machine):
            self.now += 8
            return super().suspend(machine)

        def resume(self, machine, clock):
            self.exec_seconds = 2
            self.now += 1
            return super().resume(machine, clock)

    side = Timed()
    monkeypatch.setattr("hostbox.bench.sides.perf_counter", lambda: side.now)
    return side


def test_a_sample_times_to_the_first_exec_and_not_the_delete(timed_side):
    sample = one_create(timed_side)
    assert sample.error is None
    assert sample.ms == 3000
    assert list(sample.phases.items()) == [
        ("accept", 1000), ("exec", 2000), ("delete", 4000),
    ]


def test_wrong_output_is_an_error():
    sample = one_create(Side(said="something cached"))
    assert sample.ms is None
    assert "something cached" in sample.error


def test_a_non_zero_exit_is_an_error():
    with pytest.raises(WrongWork):
        check(1, "n", "n")


def test_a_machine_the_runtime_still_holds_is_an_error():
    sample = one_create(Side(left=2))
    assert "still holds 2" in sample.error


def test_a_clean_warmup_leaves_nothing_behind():
    assert warmed([Side(), Side()]) == []


def test_a_failed_warmup_keeps_its_error_and_drops_its_timing():
    sides = [Side(), Side(left=1), Side(said="something cached")]
    held, wrong = warmed(sides)
    assert held.error == "warmup: WrongWork: the runtime still holds 1 of m"
    assert "something cached" in wrong.error
    assert (held.ms, held.phases) == (None, {})
    assert (wrong.ms, wrong.phases) == (None, {})


def test_exec_needs_the_nonce_back():
    assert one_exec(Side(), "m").error is None
    assert one_exec(Side(said="stale"), "m").error


def test_burst_counts_every_machine():
    samples, rate = burst([Side()] * 8)
    assert [s.error for s in samples] == [None] * 8
    assert rate > 0


def test_a_failed_exec_still_deletes_the_machine():
    side = Side(said="wrong")
    assert one_create(side).error
    assert side.deleted == 1


def test_a_run_stops_at_its_first_error():
    assert len(create_exec([Side(said="wrong")], 20)) == 1


HOLDING = pytest.mark.parametrize("scenario", [exec_, start_exec, resume])


@HOLDING
def test_a_machine_left_behind_voids_the_run(scenario):
    summary = summarize(found := scenario([Side(left=1)], 2))
    assert summary["status"] == "errors"
    assert summary["percentiles"] is None
    assert found[-1].error == "WrongWork: the runtime still holds 1 of " + (
        "m" if scenario is exec_ else "started"
    )


@HOLDING
def test_a_delete_that_fails_voids_the_run(scenario):
    found = scenario([WontDelete()], 2)
    assert found[-1].error == "WrongWork: delete refused"
    assert summarize(found)["status"] == "errors"


@HOLDING
def test_a_clean_removal_adds_no_sample(scenario):
    found = scenario([Side()], 2)
    assert [s.error for s in found] == [None, None]
    assert summarize(found)["status"] == "ok"


@HOLDING
def test_every_side_is_removed_after_one_fails(scenario):
    sides = [Side(), WontDelete(), Side(left=1)]
    found = scenario(sides, 1)
    assert sum(s.error is not None for s in found) == 2
    assert (sides[0].deleted, sides[2].deleted) == (1, 1)


@HOLDING
def test_a_failed_turn_still_checks_the_removal(scenario):
    found = scenario([Side(said="wrong", left=1)], 2)
    assert "wrong" in found[0].error
    assert "still holds 1" in found[-1].error
    assert len(found) == 2


def test_start_exec_removes_the_machine_it_last_started():
    side = Side()
    start_exec([side], 1)
    assert side.gone == "started"


def test_a_failed_exec_still_counts_what_the_runtime_holds():
    assert "still holds 1" in one_create(Side(said="wrong", left=1)).error


class Stuck:
    def __init__(self, *finals):
        self.finals = list(finals)

    def create(self, body):
        return {"id": "op", "machineId": "m", "state": "queued"}

    def wait(self, answer, seconds=None):
        assert seconds is not None, "a sample must not wait for ever"
        return self.finals.pop(0)


def built(digest):
    return {"id": "m", "template": {"digest": digest}}


def test_a_create_that_never_settles_is_an_error_and_not_a_hang():
    queued = {"id": "op", "type": "create", "machineId": "m", "state": "queued"}
    side = Hostbox(Stuck(queued), None)
    with pytest.raises(WrongWork, match="still queued"):
        side.create(Clock(), "n")


def test_a_template_that_changes_during_a_run_is_an_error():
    side = Hostbox(Stuck(built("sha256:a"), built("sha256:a"), built("sha256:b")), None)
    side.create(Clock(), "1")
    side.create(Clock(), "2")
    with pytest.raises(WrongWork, match="template changed"):
        side.create(Clock(), "3")


def test_a_create_can_name_its_template():
    class Told(Stuck):
        def create(self, body):
            self.body = body
            return super().create(body)

    client = Told(built("sha256:a"))
    Hostbox(client, None, "private").create(Clock(), "n")
    assert client.body["templateId"] == "private"


class Unreadable(Side):
    def create(self, clock, nonce):
        clock.mark("accept")
        clock.steps += [{"step": "launch", "ms": "soon"}]
        return "m"


def test_steps_that_cannot_be_read_never_keep_a_machine():
    side = Unreadable()
    sample = one_create(side)
    assert (side.deleted, sample.error, sample.steps) == (1, None, None)
    with running(side, []):
        pass
    assert side.deleted == 2


def test_every_attempt_of_the_operation_counts_in_its_split():
    attempts = [{"step": "boot", "ms": 99, "failed": True}, {"step": "boot", "ms": 101}]
    assert split({"accept": 5, "converge": 245}, attempts) == {"boot": 200, "rest": 50}


def test_steps_that_began_before_the_answer_reached_the_client_are_trusted():
    phases = {"accept": 60, "converge": 2}
    assert split(phases, [{"step": "disk", "ms": 50}]) == {"disk": 50, "rest": 12}


def test_steps_that_outrun_their_accept_and_converge_are_not_trusted():
    phases = {"accept": 5, "converge": 105}
    assert split(phases, [{"step": "launch", "ms": 100}] * 2) is None
    trusted = Sample("hostbox", 2, {}, None, {"launch": 1, "rest": 1})
    untrusted = Sample("hostbox", 2, {}, None, None)
    assert summarize([trusted, untrusted])["steps"] is None


def test_a_resume_that_started_fresh_is_an_error():
    class Woke(Stuck):
        def act(self, machine, action, body=None):
            return {"id": "op", "machineId": machine, "state": "queued"}

    fresh = {"id": "m", "runtime": {"processesPreserved": False}}
    with pytest.raises(WrongWork, match="started fresh"):
        Hostbox(Woke(fresh), None).resume({"id": "m"}, Clock())


def test_a_resume_another_client_did_is_an_error():
    """The API answers a resume of a running machine with the machine, so the
    restore happened outside the sample's clock."""

    class Running(Stuck):
        def act(self, machine, action, body=None):
            return {"id": machine, "runtime": {"processesPreserved": True}}

    with pytest.raises(WrongWork, match="was not this sample's"):
        Hostbox(Running({}), None).resume({"id": "m"}, Clock())


def test_resume_times_only_the_resume_and_first_exec(timed_side):
    found = resume([timed_side], 2)
    assert [s.image_bytes for s in found] == [7, 7]
    for s in found:
        assert s.ms == 3000
        assert list(s.phases.items()) == [
            ("suspend", 8000), ("accept", 1000), ("exec", 2000), ("second_exec", 16000),
        ]
