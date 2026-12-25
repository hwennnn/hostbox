import pytest
from cli_rig import Rig
from mcp_agent import Agent


@pytest.fixture
def hostbox(tmp_path):
    rig = Rig(tmp_path).up()
    yield rig
    rig.stop()


@pytest.fixture
def agent(hostbox):
    connected = Agent(hostbox.env())
    yield connected
    connected.close()


@pytest.fixture
def admin(hostbox):
    connected = Agent(hostbox.env(), "--admin")
    yield connected
    connected.close()


@pytest.fixture
def offline(tmp_path):
    connected = Agent(Rig(tmp_path).env())
    yield connected
    connected.close()


@pytest.fixture
def scoped(agent, hostbox):
    agent.tool("create_machine", name="mine")
    agent.tool("create_machine", name="other")
    connected = Agent(hostbox.env(), "--machine", "mine")
    yield connected
    connected.close()
