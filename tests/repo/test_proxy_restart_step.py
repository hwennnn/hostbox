"""The installed proxy-restart step times the allowed answer, and sees any tunnel."""

import re
import subprocess
from pathlib import Path

SCRIPT = (Path(__file__).parents[2] / "scripts/installed-isolation.sh").read_text()
# A request asked at 101 whose answer completes at 105, from a clock in a file.
SLOW = """date() { cat clock; }
curl() { case "$*" in *pypi*) echo 105 >clock; printf 200/200;; *) printf 000/403;; esac
}
"""


def found(pattern: str) -> str:
    return re.search(pattern, SCRIPT, re.S)[1]


def test_an_allowed_answer_is_timed_when_it_completes(tmp_path):
    asks = found(r"    asks='(.*?)'\n").replace("while :; do", "for once in 1; do")
    (tmp_path / "clock").write_text("101\n")
    said = subprocess.check_output(["sh", "-c", SLOW + asks], cwd=tmp_path, text=True)
    bound = found(r"-v bound=\"\$bound\" '(.*?)'")
    awk = ["awk", "-v", "t=100", "-v", "run=1", "-v", "bound=3", bound]
    done = subprocess.run(awk, input=said, capture_output=True, text=True)
    assert "allowed again 5.00 s" in done.stdout
    assert done.returncode == 1


def test_a_refused_host_tunnelled_to_fails_the_step():
    refused = found(r"! awk '(.*?)' \"\$probes/said\"")
    for row, caught in [("105 200/200 301/200", True), ("105 200/200 000/403", False),
                        ("105 200/200 200/200", True)]:  # fmt: skip
        said = subprocess.check_output(["awk", refused], input=row, text=True)
        assert bool(said) == caught, row
