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
