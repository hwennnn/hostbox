from hostbox.client.client import Client


def test_an_agent_lists_secrets_and_deletes_one_it_names_twice(hostbox, agent):
    body = {"value": "sk-real", "hosts": ["api.anthropic.com"]}
    Client(hostbox.url, (hostbox.home / ".hostbox" / "token").read_text()).put_secret(
        "KEY", body
    )
    (listed,) = agent.tool("list_secrets")["secrets"]
    assert listed["name"] == "KEY" and "value" not in listed
    refused, said = agent.call("delete_secret", name="KEY", confirm="OTHER")
    assert refused and said["code"] == "bad_request"
    assert agent.tool("delete_secret", name="KEY", confirm="KEY") == {"deleted": True}
    refused, said = agent.call("delete_secret", name="KEY", confirm="KEY")
    assert said["code"] == "not_found" and "list_secrets" in said["next"]
