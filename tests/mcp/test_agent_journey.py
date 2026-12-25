def test_scripted_agent_creates_and_deletes_a_machine(agent):
    started = agent.ask(
        "initialize", protocolVersion="2025-06-18", capabilities={},
        clientInfo={"name": "scripted", "version": "1"},
    )  # fmt: skip
    assert "tools" in started["result"]["capabilities"]
    agent.write(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}')
    assert {"create_machine", "delete_machine"} <= set(agent.tools())

    host = agent.tool("get_host")
    template = agent.tool("list_templates")["templates"][0]
    made = agent.tool(
        "create_machine", name="scratch", templateId=template["id"],
        vcpus=host["limits"]["maxMachineVcpus"], metadata={"task": "journey"},
    )  # fmt: skip
    assert (made["name"], made["state"]) == ("scratch", "running")

    found = agent.tool("list_machines", metadata={"task": "journey"})
    assert [m["id"] for m in found["machines"]] == [made["id"]]
    assert agent.tool("stop_machine", machine="scratch")["state"] == "stopped"
    assert agent.tool("start_machine", machine=made["id"])["state"] == "running"
    assert agent.tool("get_machine", machine="scratch")["slotHeld"] is True
    worked = agent.tool("exec", machine="scratch", cmd="echo done > /data/note")
    assert worked["exitCode"] == 0
    read = agent.tool("exec", machine="scratch", cmd="cat /data/note")
    assert read["guestOutput"]["stdout"] == "done\n"
    renamed = agent.tool("update_machine", machine="scratch", name="kept")
    assert renamed["name"] == "kept"

    gone = agent.tool("delete_machine", machine="kept", confirm="kept")
    assert gone == {"deleted": True}
    assert agent.tool("list_machines")["machines"] == []
    assert agent.tool("get_machine", machine="kept")["state"] == "deleted"
