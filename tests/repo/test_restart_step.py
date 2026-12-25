"""The installed restart step's reach ends at the host's answer, not at its body."""

import re
import subprocess
from pathlib import Path

SCRIPT = (Path(__file__).parents[2] / "scripts/installed-isolation.sh").read_text()
# A host that answers a HEAD at once, and whose 49 MB body outlasts --max-time.
SLOW_BODY = """curl() {
    case " $* " in *" -I "*) printf 200;; *) printf 000; return 28;; esac
}
"""


def test_the_reach_asks_for_the_head_and_reads_200_from_a_host_with_a_slow_body():
    reach = re.search(r"\nrestart\)\n.*?    reach='(.*?)'\n", SCRIPT, re.S)[1]
    ask = ["sh", "-c", SLOW_BODY + reach]
    said = subprocess.run(ask, capture_output=True, text=True)
    assert (said.stdout, said.returncode) == ("200", 0), said
