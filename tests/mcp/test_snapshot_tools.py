def test_an_agent_saves_a_disk_and_makes_a_machine_from_it(admin):
    agent = admin
    made = agent.tool("create_machine", name="src")
    agent.tool("write_file", machine="src", path="/data/note", content="kept")
    refused, said = agent.call("save_snapshot", machine="src", name="saved")
    assert refused
    assert said["code"] == "machine_not_stopped"
    agent.tool("stop_machine", machine="src")
    saved = agent.tool("save_snapshot", machine="src", name="saved")
    assert (saved["name"], saved["state"]) == ("saved", "ready")
    assert saved["machineId"] == made["id"]
    assert agent.tool("get_snapshot", snapshot="saved") == saved
    assert agent.tool("list_snapshots") == {"snapshots": [saved]}
    agent.tool("create_machine", name="copy", snapshotId="saved")
    read = agent.tool("read_file", machine="copy", path="/data/note")
    assert read["guestOutput"]["content"] == "kept"
    refused, said = agent.call("delete_snapshot", snapshot="saved", confirm="other")
    assert refused
    assert said["code"] == "delete_confirmation_required"
    gone = agent.tool("delete_snapshot", snapshot="saved", confirm=saved["id"])
    assert gone == {"deleted": True}
    assert agent.tool("list_snapshots") == {"snapshots": []}


def test_a_save_that_outlasts_its_wait_answers_the_operation(agent):
    agent.tool("create_machine", name="src", desiredState="stopped")
    answer = agent.tool("save_snapshot", machine="src", name="saved", wait_seconds=0)
    assert answer["type"] == "snapshot"
    assert answer["snapshotId"].startswith("sn_")


def test_an_agent_forks_a_stopped_machine_and_may_delete_what_it_forked(agent):
    agent.tool("create_machine", name="src")
    agent.tool("write_file", machine="src", path="/data/note", content="kept")
    refused, said = agent.call("fork_machine", machine="src", name="kid", count=2)
    assert (refused, said["code"]) == (True, "machine_not_stopped")
    assert "fork_machine" in said["next"]
    agent.tool("stop_machine", machine="src")
    forked = agent.tool("fork_machine", machine="src", name="kid", count=2)
    assert forked["copyOnWrite"] is False
    made = forked["machines"]
    assert [(m["name"], m["state"]) for m in made] == [
        ("kid-1", "stopped"), ("kid-2", "stopped")
    ]  # fmt: skip
    assert agent.tool("list_snapshots") == {"snapshots": []}
    read = agent.tool("read_file", machine="kid-2", path="/data/note")
    assert read["guestOutput"]["content"] == "kept"
    gone = agent.tool("delete_machine", machine="kid-1", confirm="kid-1")
    assert gone == {"deleted": True}


def test_a_fork_that_fails_still_leaves_its_children_to_the_session():
    from hostbox.client.client import HostboxError
    from hostbox.mcp.tools import TOOLS, session

    class Forking:
        deleted: list[str] = []

        def fork(self, machine, name, count):
            ops = [{"id": f"op_{n}", "machineId": f"m_{n}"} for n in (1, 2)]
            return {"operations": ops, "copyOnWrite": False}

        def settle(self, answer, seconds):
            if answer["id"] == "op_1":
                raise HostboxError(
                    {"code": "disk_failed", "message": "no disk", "retryable": False}
                )
            return {"id": answer["machineId"], "state": "stopped"}

        def machine(self, name):
            return {"id": name}

        def delete(self, machine, confirm):
            self.deleted.append(machine)
            return {"id": f"op_d_{machine}", "machineId": machine}

    tools, client = session({t.name: t for t in TOOLS}), Forking()
    try:
        tools["fork_machine"].call(
            client, {"machine": "src", "name": "kid", "count": 2}
        )
    except HostboxError as error:
        assert error.error["code"] == "disk_failed"
    for kid in ("m_1", "m_2"):
        tools["delete_machine"].call(client, {"machine": kid, "confirm": kid})
    assert client.deleted == ["m_1", "m_2"]
