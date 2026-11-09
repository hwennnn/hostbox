import os

import pytest
from journey import ADDRESS, TOKEN, run


@pytest.mark.install
def test_a_stranger_runs_a_command_in_a_new_machine():
    address, token = os.environ.get(ADDRESS), os.environ.get(TOKEN)
    if not (address and token):
        pytest.fail(f"set {ADDRESS} to the /mcp address and {TOKEN} to an agent token")
    answers, timings = run(address, token)
    assert answers["initialize"]["serverInfo"]["name"] == "hostbox"
    assert answers["create_machine"]["state"] == "running", answers["create_machine"]
    assert answers["exec"]["guestOutput"]["stdout"] == "hello\n", answers["exec"]
    assert answers["delete_machine"] == {"deleted": True}
    assert [name for name, _ in timings] == list(answers)
