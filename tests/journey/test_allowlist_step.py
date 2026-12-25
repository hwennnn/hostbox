"""The owner's journey's allowlist step proves the proxy, not the host's link."""

import re
import subprocess
from pathlib import Path

SCRIPT = (Path(__file__).parents[2] / "scripts/journey.sh").read_text()
# A guest on a link that brings in 1.3 MB in 10 s: pypi.org's 49 MB index times out.
GUEST = r"""curl() { for a; do u=$a; done
case $u in
https://pypi.org/simple/) printf 200:1340377
    echo "curl: (28) Operation timed out after 10000 milliseconds" >&2; return 28 ;;
https://pypi.org/*) printf 200:16337 ;;
*) printf 000:0 ;;
esac; }
"""
STUBS = """as_all() { :; }
track() { :; }
drop() { :; }
ssh() { echo 192.168.5.15; }
in_guest() { JOURNEY_1=placeholder sh -c "$GUEST$2"; }
n=1 secret=JOURNEY_1 value=secret-1 port=80 target=host
"""


def step(name: str) -> str:
    return re.search(rf"\n({name}\(\) \{{.*?\n\}}\n)", SCRIPT, re.S)[1]


def test_the_allowed_host_answers_on_a_slow_link():
    want = re.search(r"\n(want\(\) .*?\n)", SCRIPT)[1]
    run = subprocess.run(["sh", "-c", want + step("allowlist") + STUBS + "allowlist"],
                         env={"GUEST": GUEST, "PATH": "/usr/bin:/bin"},
                         capture_output=True, text=True)  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr
