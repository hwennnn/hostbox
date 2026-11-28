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


def test_the_allowed_host_is_timed_to_its_answer_and_not_to_its_body(tmp_path):
    """A GET of pypi.org/simple/ carries 49 MB, whose download the proxy does not
    decide: a head answered at 102 counts, a body ending at 109 would not."""
    stub = """date() { cat clock; }
curl() { case "$*" in *pypi*) case " $* " in *" -I "*) echo 102;; *) echo 109;; esac \\
>clock; printf 200/200;; *) printf 000/403;; esac
}
"""
    asks = found(r"    asks='(.*?)'\n").replace("while :; do", "for once in 1; do")
    (tmp_path / "clock").write_text("101\n")
    said = subprocess.check_output(["bash", "-c", stub + asks], cwd=tmp_path, text=True)
    assert said.split()[0] == "102" and said.split()[-1] == "101", said
    bound = found(r"-v bound=\"\$bound\" '(.*?)'")
    awk = ["awk", "-v", "t=100", "-v", "run=1", "-v", "bound=3", bound]
    done = subprocess.run(awk, input=said, capture_output=True, text=True)
    assert "allowed again 2.00 s" in done.stdout and done.returncode == 0


def test_a_refused_host_tunnelled_to_fails_the_step():
    refused = found(r"! awk '(.*?)' \"\$probes/said\"")
    for row, caught in [("105 200/200 301/200", True), ("105 200/200 000/403", False),
                        ("105 200/200 200/200", True)]:  # fmt: skip
        said = subprocess.check_output(["awk", refused], input=row, text=True)
        assert bool(said) == caught, row


def test_a_failed_step_keeps_its_probe_file_and_a_passed_one_removes_it(tmp_path):
    gone = found(r"\n(    gone\(\) \{\n.*?\n    \}\n)")
    for ended, kept in [(1, True), (0, False)]:
        probes = tmp_path / str(ended)
        probes.mkdir()
        (probes / "said").write_text("101.0 200/200 000/403\n")
        run = f"probes={probes} made=\n{gone}trap gone EXIT\nexit {ended}"
        done = subprocess.run(["bash", "-c", run], capture_output=True, text=True)
        assert done.returncode == ended
        assert (probes / "said").exists() == kept
        assert (f"{probes}/said" in done.stderr) == kept, done.stderr


def test_the_answers_are_counted_by_answer_and_not_by_line(tmp_path):
    counted = found(r"answers: \$\((cut .*?)\)\"\n")
    (tmp_path / "said").write_text("105 200/200 000/403 104\n107 200/200 000/403 106\n")
    run = f"probes={tmp_path}; {counted}"
    said = subprocess.check_output(["bash", "-c", run], text=True)
    assert said.split() == ["2", "200/200", "000/403"], said
