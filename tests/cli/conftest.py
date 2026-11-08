import pytest
from cli_rig import Rig


@pytest.fixture
def hostbox(tmp_path):
    rig = Rig(tmp_path).up()
    yield rig
    rig.stop()
