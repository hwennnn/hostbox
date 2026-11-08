import sys
import time
from contextlib import closing
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from subprocess import PIPE, Popen

import pytest
from test_store import NOW, ROOMY, idempotency, machine, operation, slot

from hostbox.store.store import Store


def hold(path):
    with Store(path).transaction() as tx:
        tx.remember(idempotency("held"))
        tx.insert_operation(operation("op_held"))
        tx.acquire_slot(slot(), ROOMY)
        tx.append_event(NOW, "held", {})
        print("inside", flush=True)
        sys.stdin.read()


def churn(path, start):
    store = Store(path)
    for n in range(int(start), 1_000_000):
        with store.transaction() as tx:
            tx.remember(idempotency(f"k{n}"))
            tx.insert_operation(operation(f"op_{n}", state="succeeded"))
            tx.append_event(NOW, "churn", {})
            tx.write_machine(tx.machine("m_1"))
        print(n, flush=True)


def wait_for_go():
    print("ready", flush=True)
    sys.stdin.readline()


def first_open(path):
    wait_for_go()
    print(Store(path).meta.install_id, flush=True)


def contend(path, who, rounds):
    one_slot = replace(ROOMY, max_instances=1)
    with closing(Store(path)) as store:
        wait_for_go()
        for n in range(int(rounds)):
            with store.transaction() as tx:
                assert tx.write_machine(tx.machine("m_1"))
                held = tx.acquire_slot(slot(f"m_{who}", f"i_{n}"), one_slot) is not None
                assert len(tx.slots()) <= 1
                tx.append_event(NOW, "tick", {"who": who, "held": held})
            with store.transaction() as tx:
                tx.release_slot(f"m_{who}", NOW)
            time.sleep(0.002)


SEEDED = ("m_1", "m_a", "m_b")


@pytest.fixture
def spawn():
    children = []

    def start(*args):
        command = [sys.executable, __file__, *map(str, args)]
        children.append(Popen(command, stdin=PIPE, stdout=PIPE, text=True))
        return children[-1]

    yield start
    for child in children:
        child.kill()
        child.communicate()


def go(children):
    for child in children:
        assert child.stdout.readline() == "ready\n"
    for child in children:
        print("go", file=child.stdin, flush=True)


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    with closing(Store(path)) as store, store.transaction() as tx:
        for id in SEEDED:
            tx.insert_machine(machine(id))
    return path


def test_kill_9_inside_a_transaction_leaves_nothing(path, spawn):
    child = spawn("hold", path)
    assert child.stdout.readline() == "inside\n"
    child.kill()
    assert child.wait() == -9
    with closing(Store(path)) as store, store.transaction() as tx:
        assert tx.replay("held", "f") is None
        assert tx.operation("op_held") is None
        assert tx.slots() == []
        assert tx.events_after(len(SEEDED), 10) == []
        assert tx.machine("m_1") == machine()


def test_kill_9_while_committing_leaves_whole_transactions(path, spawn):
    written = 0
    for round_ in range(6):
        child = spawn("churn", path, written)
        for _ in range(20 + 7 * round_):
            acknowledged = int(child.stdout.readline())
        child.kill()
        assert child.wait() == -9
        with closing(Store(path)) as store, store.transaction() as tx:
            written = len(tx.events_after(len(SEEDED), 10_000))
            assert written > acknowledged
            assert tx.machine("m_1").revision == 1 + written
            for n in range(written + 1):
                assert (tx.replay(f"k{n}", "f") is not None) is (n < written)
                assert (tx.operation(f"op_{n}") is not None) is (n < written)


def test_first_open_from_many_processes_makes_one_install_id(tmp_path, spawn):
    for round_ in range(5):
        path = tmp_path / f"{round_}.sqlite3"
        children = [spawn("first_open", path) for _ in range(8)]
        go(children)
        ids = {child.stdout.readline() for child in children}
        with closing(Store(path)) as store:
            assert ids == {f"{store.meta.install_id}\n"}


def test_two_processes_contending_on_one_file_lose_nothing(path, spawn):
    rounds = 150
    children = [spawn("contend", path, who, rounds) for who in "ab"]
    go(children)
    assert [child.wait(60) for child in children] == [0, 0]
    with closing(Store(path)) as store, store.transaction() as tx:
        events = tx.events_after(len(SEEDED), 10_000)
        assert tx.machine("m_1").revision == 1 + 2 * rounds
        first = len(SEEDED) + 1
        assert [e.seq for e in events] == list(range(first, first + 2 * rounds))
    assert {e.data["who"] for e in events if e.data["held"]} == {"a", "b"}
    assert sum(a.data["who"] != b.data["who"] for a, b in pairwise(events)) > 1


if __name__ == "__main__":
    mode, path, *rest = sys.argv[1:]
    globals()[mode](Path(path), *rest)
