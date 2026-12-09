import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parents[2]
FOLDER = ROOT / "templates" / "desktop"
DOCKERFILE = (FOLDER / "Dockerfile").read_text()
NAMED = "ARG HOSTBOX_BASE=hostbox-template-base\nFROM $HOSTBOX_BASE\n"
SCRIPT = (FOLDER / "hostbox-desktop").read_text()
SPEC = (ROOT / "docs/spec/desktop.md").read_text()


def xvnc_flags() -> list[str]:
    line = SCRIPT.replace("\\\n", " ").split("setsid Xvnc :0", 1)[1].split("<")[0]
    flags: list[str] = []
    for word in line.split():
        flags += [word] if re.fullmatch(r"-[A-Za-z]+", word) else []
        flags[-1] += "" if flags[-1] == word else f" {word}"
    return flags


def test_the_desktop_is_base_with_its_users_and_files_and_starts_nothing():
    assert DOCKERFILE.startswith(NAMED)
    assert "\nLABEL hostbox.desktop=true hostbox.min_mem_mib=2048\n" in DOCKERFILE
    assert "mv /etc/passwd /etc/group /etc/hostbox/" in DOCKERFILE
    assert "ln -s ../run/passwd /etc/passwd" in DOCKERFILE
    assert DOCKERFILE.endswith("\nCOPY hostbox-desktop /usr/local/bin/\n"
                               "COPY browser.py /usr/local/lib/hostbox/\n"
                               "RUN chmod 0755 /usr/local/bin/hostbox-desktop"
                               " && chmod 0644 /usr/local/lib/hostbox/browser.py\n"
                               "LABEL hostbox.vcpus=2\n")
    assert not re.search(r"^(ENTRYPOINT|CMD|USER)|hostbox-(init|job)", DOCKERFILE, re.M)


def test_xvnc_serves_a_unix_socket_and_listens_on_no_port():
    flags = xvnc_flags()
    assert {"-rfbport -1", "-nolisten tcp", "-nolisten local", "-rfbunixmode 0600",
            '-rfbunixpath "$run/vnc.sock"'} <= {*flags}  # fmt: skip
    assert "run=/run/hostbox-desktop " in SCRIPT
    named = {word for code in re.findall("`([^`]+)`", SPEC) for word in code.split()}
    assert {flag.split()[0] for flag in flags} <= named


def test_the_script_runs_as_desktop_and_shows_no_secret():
    assert '[ "$(id -un)" = desktop ] ||' in SCRIPT
    assert "| xauth -q source -\n" in SCRIPT
    assert 'chmod 0600 "$x11/X0"\nchmod 0700 "$x11"\n' in SCRIPT
    assert "--no-sandbox" in SCRIPT and "remote-debugging" not in SCRIPT
    broker = (FOLDER / "browser.py").read_text()
    assert "--remote-debugging-pipe" in broker and "remote-debugging-port" not in broker


def test_a_start_clears_the_profile_lock_a_stop_left_unless_chromium_runs(tmp_path):
    lock = re.search(r"^pgrep -U .* -x chromium .*$", SCRIPT, re.M)
    assert lock, "the script does not clear Chromium's profile lock"
    (tmp_path / "chromium").mkdir()
    for running in (0, 1):
        (tmp_path / "chromium/SingletonLock").symlink_to("an-old-hostname-50")
        line = lock[0].replace("$(id -u)", "1002")
        stub = f"pgrep() {{ return {1 - running}; }}; home={tmp_path}; {line}"
        subprocess.run(["sh", "-c", stub], check=False)
        kept = (tmp_path / "chromium/SingletonLock").is_symlink()
        assert kept == bool(running), running
        (tmp_path / "chromium/SingletonLock").unlink(missing_ok=True)


# GNU timeout's own: the command in a process group of its own, all of which the
# deadline ends.
TIMEOUT = f"""#!{sys.executable}
import os, signal, subprocess, sys
with open(os.environ["LOG"], "a") as log:
    print("timeout", sys.argv[1], file=log)
child = subprocess.Popen(sys.argv[2:], process_group=0)
try:
    sys.exit(child.wait(float(sys.argv[1])))
except subprocess.TimeoutExpired:
    os.killpg(child.pid, signal.SIGTERM)
    sys.exit(124)
"""


def run_stop(tmp_path, quits: bool, windows=(41, 42), close="") -> list[str]:
    """`hostbox-desktop stop` on stand-ins: a Chromium that exits when its windows
    are asked to close, or one that never exits."""
    bin, log = tmp_path / "bin", tmp_path / "log"
    bin.mkdir()
    stubs = {
        "id": "echo desktop",
        "pgrep": 'echo "pgrep $*" >>"$LOG"; case "$*" in *chromium*) '
        + ('[ ! -e "$LOG.quit" ] && echo 70 ;; ' if quits else "echo 70 ;; ")
        + "*Xvnc*) exit 1 ;; *) echo 70 ;; esac",
        "xdotool": 'echo "xdotool $*" >>"$LOG"; printf "%s\\n" '
        + " ".join(map(str, windows)),
        "wmctrl": f'echo "wmctrl $*" >>"$LOG"; {close}'
        + '[ "$3" = 42 ] && touch "$LOG.quit"; :',
        "sleep": 'echo "sleep $*" >>"$LOG"; exec /bin/sleep "$@"',
        "rm": 'echo "rm $*" >>"$LOG"',
    }
    for name, body in stubs.items():
        (bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin / name).chmod(0o755)
    (bin / "timeout").write_text(TIMEOUT)
    (bin / "timeout").chmod(0o755)
    script = tmp_path / "hostbox-desktop"
    script.write_text(SCRIPT.replace("kill -", 'echo "kill $pid" >>"$LOG"; : -'))
    env = {"PATH": f"{bin}:/usr/bin:/bin", "LOG": str(log)}
    subprocess.run(["bash", str(script), "stop"], env=env, check=True, timeout=30)
    return log.read_text().splitlines()


def test_a_stop_closes_chromiums_windows_through_the_wm_and_waits_for_it(tmp_path):
    log = run_stop(tmp_path, quits=True)
    assert "wmctrl -i -c 42" in log, "the stop does not close Chromium's windows"
    found = log.index("xdotool search --class chromium")
    quit = log.index("wmctrl -i -c 42")
    assert log[found - 1] == "timeout 5"
    assert log[found + 1 : quit + 1] == ["wmctrl -i -c 41", "wmctrl -i -c 42"]
    assert log.index("kill 70") > quit
    assert any("pgrep" in line and "chromium" in line for line in log[quit + 1 :])


def test_slow_closes_and_a_chromium_that_stays_hold_the_stop_5_seconds_in_all(tmp_path):
    began = time.monotonic()
    log = run_stop(tmp_path, quits=False, windows=(41, 43, 44, 45),
                   close="/bin/sleep 1.6; ")  # fmt: skip
    took = time.monotonic() - began
    # 5 s, and the stand-ins' own start on a busy computer
    assert took < 7, f"four slow closes held the stop {took:.1f} s"
    assert took > 4.5, f"the stop waited {took:.1f} s for Chromium, not 5"
    assert log.index("kill 70") > log.index("xdotool search --class chromium")
    assert log[-1].startswith("rm -f /tmp/.X0-lock")
