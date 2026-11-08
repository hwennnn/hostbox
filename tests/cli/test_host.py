from hostbox.cli.host import self_test
from hostbox.client.client import Client


def test_the_self_test_creates_execs_and_deletes_on_a_real_api(hostbox, capsys):
    client = Client(hostbox.url, (hostbox.home / ".hostbox/token").read_text())
    self_test(client)
    assert [m for m in client.machines() if m["state"] != "deleted"] == []
    assert capsys.readouterr().out.startswith("Self-test passed:")
