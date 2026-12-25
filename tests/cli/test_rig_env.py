"""A rig's hostboxd starts on a host where a setting it was given has no value."""

import subprocess
import sys

from cli_rig import Rig


def test_a_setting_with_no_value_is_left_out_of_the_environment(tmp_path):
    """On a Firecracker host with no Docker, the isolation rig finds no socket."""
    env = Rig(tmp_path, DOCKER_SOCKET=None, HOSTBOX_LOG_LEVEL="debug").env()
    assert "DOCKER_SOCKET" not in env and env["HOSTBOX_LOG_LEVEL"] == "debug"
    said = subprocess.run([sys.executable, "-c", "print('ran')"], env=env, text=True,
                          capture_output=True)  # fmt: skip
    assert said.stdout == "ran\n"
