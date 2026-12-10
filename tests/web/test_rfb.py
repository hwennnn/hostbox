import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")


@pytest.mark.parametrize("name", ["rfb.test.mjs", "screen.test.mjs", "chat.test.mjs"])
def test_the_decoder_and_the_viewer_hold_under_node(name):
    if NODE is None:
        pytest.skip("needs node, for its built-in test runner")
    test = Path(__file__).with_name(name)
    ran = subprocess.run([NODE, "--test", str(test)], capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr
