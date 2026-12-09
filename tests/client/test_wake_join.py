"""A caller that may not read another caller's wake joins it by reading the machine."""

from hostbox.client.client import HostboxError, made_here
from hostbox.client.wake import woken


class Joining:
    """A machine another token is starting: its operation is not this caller's to
    read, and the start ends at the machine's `finish`-th read."""

    def __init__(self, finish):
        self.reads, self.calls, self.state, self.finish = [], [], "starting", finish

    def machine(self, ref):
        self.reads.append(ref)
        self.state = "running" if len(self.reads) >= self.finish else self.state
        return {"id": "m_1", "state": self.state, "operationId": "op_other"}

    def request(self, method, path):
        assert (method, path) == ("GET", "/v1/operations/op_other")
        raise HostboxError(made_here("not_found", "no operation op_other", False))

    def act(self, *_):
        raise AssertionError("a second wake")

    def call(self, _seconds, ref):
        self.calls.append(ref)
        if self.state != "running":
            raise HostboxError(made_here("machine_not_running", "starting", False))
        return {"ok": True}


def test_a_wake_that_ends_between_the_two_reads_is_called_again():
    machine = Joining(finish=2)
    assert woken(machine, "d", machine.call, 1) == {"ok": True}
    assert machine.calls == ["d", "m_1"]


def test_a_wake_that_ends_while_watched_is_called_again_by_its_id():
    machine, heard = Joining(finish=4), {}
    assert woken(machine, "d", machine.call, 1, noted=heard.update) == {"ok": True}
    assert machine.calls == ["d", "m_1"] and heard["type"] == "start"
    assert "operationId" not in heard
