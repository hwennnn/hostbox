import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from hostbox.runtime import base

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


def chromium_flags() -> list[str]:
    line = SCRIPT.replace("\\\n", " ").split('"$broker" serve chromium ', 1)[1]
    return [word for word in line.split("<")[0].split() if word.startswith("--")]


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


def test_chromium_starts_with_no_gpu_and_the_spec_lists_its_flags():
    """Measured on Firecracker under nested KVM: with no GPU, Chromium's GPU process
    loaded Mesa's llvmpipe at each first start, 72 MiB of LLVM and gallium read
    through the root disk's rate limiter, 1.5 s before the first frame. Chromium
    gives llvmpipe no WebGL, so with --disable-gpu a page loses nothing."""
    flags = chromium_flags()
    assert "--disable-gpu" in flags
    listed = re.search(r"Chromium runs with `--remote-debugging-pipe ([^`]*)`", SPEC)
    assert listed, "the spec does not list Chromium's flags"
    named = {flag.split("=")[0] for flag in flags}
    shown = {flag.split("=")[0] for flag in listed[1].split()}
    assert shown == named - {"--no-sandbox", "--hide-crash-restore-bubble"}


def test_a_start_clears_the_profile_lock_a_stop_left_unless_chromium_runs(tmp_path):
    lock = re.search(r"^ *pgrep -U .* -x chromium .*SingletonLock\"$", SCRIPT, re.M)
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


def test_a_start_opens_again_the_tabs_a_stop_left(tmp_path):
    block = re.search(r"^ *open=.*?^ *fi$", SCRIPT, re.M | re.S)
    assert block and '--hide-crash-restore-bubble "${open[@]}"' in SCRIPT
    sessions = tmp_path / "chromium/Default/Sessions"

    def opens(*args: str) -> list[str]:
        run = f"home={tmp_path} page=${{3:-about:blank}} given=$#\n{block[0]}\n"
        run += "echo ${open[@]}"
        said = subprocess.run(["bash", "-c", run, "-", *args], capture_output=True)
        return said.stdout.decode().split()

    assert opens("1280", "800") == ["--", "about:blank"]  # a first start: no session
    sessions.mkdir(parents=True)
    (sessions / "Session_13441324233693513").write_bytes(b"SNSS")
    assert opens("1280", "800") == ["--restore-last-session"]
    assert opens("1280", "800", "http://a.test/") == ["--", "http://a.test/"]


def test_after_an_unclean_end_a_start_opens_the_tabs_again_but_not_twice_in_a_minute(
    tmp_path,
):
    """Measured on Chromium 156: after a `kill -9` of the browser, the profile says
    `"exit_type":"Crashed"`, and `--restore-last-session` alone opened one new tab
    page under a "Restore pages?" bubble; with `--hide-crash-restore-bubble` too,
    every tab came back. A browser that ends so again within a minute of such a
    restore gets the page instead, so a page that ends it cannot do so every start."""
    block = re.search(r'^ *open=\(-- "\$page"\)$.*?^ *rm -f "\$run/restored"\n *fi$',
                      SCRIPT, re.M | re.S)  # fmt: skip
    assert block, "a start after an unclean end restores no tab"
    profile, run = tmp_path / "chromium/Default", tmp_path / "run"
    (profile / "Sessions").mkdir(parents=True), run.mkdir()
    (profile / "Sessions/Session_13441367478508827").write_bytes(b"SNSS")

    def opens(exit_type: str, *args: str) -> tuple[list[str], bytes]:
        prefs = f'{{"profile":{{"exit_type":"{exit_type}"}}}}'
        (profile / "Preferences").write_text(prefs)
        line = 'say() { echo "$*" >&2; }; '
        line += f"home={tmp_path} run={run} page=${{3:-about:blank}} given=$#\n"
        line += f"{block[0]}\necho ${{open[@]}}"
        said = subprocess.run(["bash", "-c", line, "-", "1280", "800", *args],
                              capture_output=True)  # fmt: skip
        return said.stdout.decode().split(), said.stderr

    restore, marked = ["--restore-last-session"], run / "restored"
    assert opens("Normal") == (restore, b"") and not marked.exists()
    assert opens("Crashed") == (restore, b"") and marked.exists()
    tabs, said = opens("Crashed")  # it ended unclean before its minute, however late
    assert tabs == ["--", "about:blank"] and b"within a minute" in said, said
    assert not marked.exists()
    assert opens("Crashed")[0] == restore and marked.exists()  # after the page
    marked.unlink()  # as the watch does once the restored browser lived a minute
    assert opens("Crashed")[0] == restore
    assert opens("Crashed", "http://a.test/")[0] == ["--", "http://a.test/"]
    assert not marked.exists()
    marked.touch()
    assert opens("Normal")[0] == restore and not marked.exists()  # a clean end


def test_a_restored_browser_s_marker_goes_once_it_has_lived_a_minute(tmp_path):
    watch = re.search(r"setsid sh -c '(sleep 60; [^']*)'", SCRIPT)
    assert watch, "nothing clears the marker of a restore whose browser lived"
    marked = tmp_path / "restored"
    for alive in (True, False):
        marked.touch()
        pid = subprocess.Popen(["sleep", "5"] if alive else ["true"])
        pid.wait() if not alive else None
        line = watch[1].replace("sleep 60", "sleep 0.2")
        subprocess.run(["sh", "-c", line, "-", str(pid.pid), str(marked)], timeout=5)
        assert marked.exists() is not alive, alive
        pid.kill(), pid.wait()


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


def run_stop(tmp_path, quits: bool, windows=(41, 42), close="", cap=60) -> list[str]:
    """`hostbox-desktop stop` on stand-ins: a Chromium that exits when its windows
    are asked to close, or one that exits only once `LOG.gone` is there."""
    bin, log = tmp_path / "bin", tmp_path / "log"
    bin.mkdir()
    stubs = {
        "id": "echo desktop",
        "pgrep": 'echo "pgrep $*" >>"$LOG"; case "$*" in *chromium*) '
        + f'[ ! -e "$LOG.{'quit' if quits else 'gone'}" ] || exit 1; '
        + f'[ -d {tmp_path}/proc ] || {{ echo 70; exit; }}; found=; '
        + f'for d in {tmp_path}/proc/*/comm; do [ -e "$d" ] || continue; '
        + 'd=${d%/comm}; echo "${d##*/}"; found=1; done; [ "$found" ] ;; '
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
    script.write_text(SCRIPT.replace("kill -", 'echo "kill $pid" >>"$LOG"; : -')
                      .replace("/proc/", f"{tmp_path}/proc/")
                      .replace("run=/run/hostbox-desktop", f"run={tmp_path}")
                      .replace("began + 60", f"began + {cap}"))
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


def chromium_at_work(tmp_path, began: float, until: float, ticks_a_second: int,
                     pid=70, after=0.0, last=True):  # fmt: skip
    """A Chromium process, its CPU time in /proc/PID/stat, from `after` until it
    exits, at until or when the test makes `LOG.gone`; the last one makes it."""
    stat = tmp_path / f"proc/{pid}/stat"
    while time.monotonic() - began < after:
        time.sleep(0.05)
    stat.parent.mkdir(parents=True)
    (stat.parent / "comm").write_text("chromium\n")
    gone = tmp_path / "log.gone"
    while (spent := time.monotonic() - began) < until and not gone.exists():
        (tmp_path / f"stat{pid}").write_text(
            f"{pid} (chromium) S{' 0' * 10} {int(spent * ticks_a_second)} 0 0\n")
        os.replace(tmp_path / f"stat{pid}", stat)
        time.sleep(0.1)
    if last:
        gone.touch()
    shutil.rmtree(stat.parent)


def test_slow_closes_and_a_chromium_that_stays_hold_the_stop_5_seconds_in_all(tmp_path):
    began = time.monotonic()
    idle = threading.Thread(target=chromium_at_work, args=(tmp_path, began, 14, 1))
    idle.start()
    log = run_stop(tmp_path, quits=False, windows=(41, 43, 44, 45),
                   close="/bin/sleep 3; ")  # fmt: skip
    took = time.monotonic() - began
    (tmp_path / "log.gone").touch()
    # 5 s, and up to 5 s of the stand-ins' own start on a busy computer: waited out,
    # the closes would take 12 s, and the idle Chromium runs 14 s.
    assert took < 10, f"four slow closes held the stop {took:.1f} s"
    assert took > 4.5, f"the stop waited {took:.1f} s for Chromium, not 5"
    assert log.index("kill 70") > log.index("xdotool search --class chromium")
    assert log[-1].startswith("rm -f /tmp/.X0-lock")
    idle.join()


def test_a_chromium_at_work_on_its_quit_holds_the_stop_until_it_ends(tmp_path):
    # Measured: in a resumed microVM on 4 KiB pages Chromium quit in 37 s, using most
    # of a CPU all along; held open by a page, it used a hundredth of one.
    began = time.monotonic()
    work = threading.Thread(target=chromium_at_work, args=(tmp_path, began, 8, 50))
    work.start()
    log = run_stop(tmp_path, quits=False)
    took = time.monotonic() - began
    work.join()
    assert 8 <= took < 11, f"a Chromium quitting for 8 s held the stop {took:.1f} s"
    assert log.index("kill 70") > log.index("wmctrl -i -c 42")


def test_the_wait_for_a_chromium_at_work_runs_no_command(tmp_path):
    # Measured: in a resumed microVM a wait that ran pgrep, id, and sleep every 0.1 s
    # took 40 to 70 % of a CPU from Chromium's quit, and the stop took 18 to 27 s.
    began = time.monotonic()
    work = threading.Thread(target=chromium_at_work, args=(tmp_path, began, 3, 50))
    work.start()
    log = run_stop(tmp_path, quits=False)
    work.join()
    took = time.monotonic() - began
    end = len(log) - log[::-1].index("pgrep -U desktop -x chromium")
    waited = log[log.index("wmctrl -i -c 42") + 1 : end]
    new = subprocess.run(["bash", "-c", "[ ${BASH_VERSINFO[0]} -lt 4 ]"]).returncode
    forks = ("id",) + ("sleep",) * new  # bash 3 reads no fraction of a second
    assert not [line for line in waited if line.startswith(forks)], waited
    asked = [line for line in waited if line.startswith("pgrep")]
    assert len(asked) <= took + 2, f"pgrep {len(asked)} times in {took:.1f} s"


def test_a_child_born_during_the_quit_holds_the_stop_while_it_works(tmp_path):
    began = time.monotonic()
    first = threading.Thread(target=chromium_at_work, args=(tmp_path, began, 2, 1),
                             kwargs={"last": False})  # fmt: skip
    child = threading.Thread(target=chromium_at_work, args=(
        tmp_path, began, 9, 60), kwargs={"pid": 71, "after": 1})
    first.start(), child.start()
    run_stop(tmp_path, quits=False)
    took = time.monotonic() - began
    first.join(), child.join()
    assert took >= 8.5, f"the stop ended {took:.1f} s in, the child still at work"


def test_a_process_that_ends_with_cpu_behind_it_hides_no_work_of_the_others(tmp_path):
    # Review: six processes of 10000 ticks each, each replaced by a new one, took
    # their ticks from the sum, and the stop ended at 5 s while one still worked.
    def stat(pid, ticks):
        (tmp_path / f"proc/{pid}").mkdir(parents=True, exist_ok=True)
        (tmp_path / f"proc/{pid}/comm").write_text("chromium\n")
        (tmp_path / f"stat{pid}").write_text(
            f"{pid} (chromium) S{' 0' * 10} {ticks} 0 0\n")
        os.replace(tmp_path / f"stat{pid}", tmp_path / f"proc/{pid}/stat")

    stat(70, 0)
    for pid in range(71, 77):
        stat(pid, 10000)
    began = time.monotonic()

    def work():
        replaced = 0
        while (spent := time.monotonic() - began) < 9:
            stat(70, int(spent * 50))
            while replaced < min(6, int(spent / 0.8)):
                stat(81 + replaced, 0)
                shutil.rmtree(tmp_path / f"proc/{71 + replaced}")
                replaced += 1
            time.sleep(0.05)
        (tmp_path / "log.gone").touch()

    worker = threading.Thread(target=work)
    worker.start()
    run_stop(tmp_path, quits=False)
    took = time.monotonic() - began
    worker.join()
    assert took >= 8.5, f"the stop ended {took:.1f} s in, a process still at work"


def test_a_chromium_at_work_for_good_holds_the_stop_to_the_cap(tmp_path):
    began = time.monotonic()
    work = threading.Thread(target=chromium_at_work, args=(tmp_path, began, 14, 50))
    work.start()
    log = run_stop(tmp_path, quits=False, cap=9)
    took = time.monotonic() - began
    work.join()
    assert 8 <= took < 11, f"a Chromium that never ends held the stop {took:.1f} s"
    assert log[-1].startswith("rm -f /tmp/.X0-lock")


def test_the_runtime_gives_the_stop_the_quits_cap_and_xvncs_3_seconds():
    cap = int(re.search(r"began \+ (\d+)\)\) \] \|\| break", SCRIPT)[1])
    assert "for _ in $(seq 30); do pgrep -U \"$(id -u)\" -x Xvnc" in SCRIPT
    assert base.SCREEN_SECONDS >= cap + 3 + 5, (cap, base.SCREEN_SECONDS)


def test_the_script_needs_no_dev_fd_which_a_microvm_lacks():
    # Measured: a Firecracker guest has no /dev/fd, so `< <(...)` failed, and under
    # `set -e` the stop ended before it closed a window.
    for form in ("<(", ">(", "/dev/fd", "/dev/std"):
        assert form not in SCRIPT, form


def test_a_start_on_a_running_screen_starts_only_a_browser_that_has_ended(tmp_path):
    """The broker ends with Chromium: a start then brings both back on the same
    screen, with the tabs of the profile's session, and starts nothing while it
    runs."""
    bin, log, run = tmp_path / "bin", tmp_path / "log", tempfile.mkdtemp(dir="/tmp")
    bin.mkdir()
    sessions = tmp_path / "home/chromium/Default/Sessions"
    sessions.mkdir(parents=True)
    (sessions / "Session_1").write_bytes(b"SNSS")
    serve = f"{sys.executable} -c \"import socket; socket.socket(1).bind('{run}/b')\""
    stubs = {"id": "echo desktop", "pgrep": 'echo "pgrep $*" >>"$LOG"; case "$*" in '
             '*Xvnc*) echo 9 ;; *serve*) [ -e "$LOG.up" ] && echo 8 ;; '
             '*) exit 1 ;; esac', "pkill": 'echo "pkill $*" >>"$LOG"',
             "setsid": f'echo "setsid $*" >>"$LOG"; {serve}; mv {run}/b '
                       f"{run}/browser.sock"}  # fmt: skip
    for name, body in stubs.items():
        (bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin / name).chmod(0o755)
    script = tmp_path / "hostbox-desktop"
    script.write_text(SCRIPT.replace("run=/run/hostbox-desktop home=/data/desktop",
                                     f"run={run} home={tmp_path}/home"))
    env = {"PATH": f"{bin}:/usr/bin:/bin", "LOG": str(log)}
    for up in (True, False):
        log.write_text(""), log.with_suffix(".up").unlink(missing_ok=True)
        up and log.with_suffix(".up").touch()
        said = subprocess.run(["bash", str(script), "1280", "800"], env=env,
                              capture_output=True, timeout=20)  # fmt: skip
        assert said.returncode == 0, said.stderr
        started = [line for line in log.read_text().splitlines() if "setsid" in line]
        assert not any("Xvnc" in line or "openbox" in line for line in started)
        if up:
            assert started == [], started
            continue
        assert len(started) == 1 and "serve chromium" in started[0], started
        assert "--restore-last-session" in started[0]
        assert Path(run, "browser.sock").is_socket()
        lines = log.read_text().splitlines()
        assert any(re.fullmatch(r"pkill -KILL -U \S+ -x chromium", x) for x in lines)
    never = '#!/bin/sh\necho "setsid $*" >>"$LOG"\n'  # a broker that never serves
    (bin / "setsid").write_text(never)
    Path(run, "browser.sock").unlink()
    said = subprocess.run(["bash", str(script), "1280", "800"], env=env,
                          capture_output=True, timeout=20)  # fmt: skip
    assert said.returncode == 1 and b"the browser did not start" in said.stderr, said
    shutil.rmtree(run)


XVNC_STAND_IN = """
import os, socket, sys, time
args = sys.argv[1:]
open(os.environ["LOG"] + ".xvnc", "w").write(" ".join(args))
if os.environ.get("XVNC_DIES"):
    sys.exit("Fatal server error: the stand-in ends unready")
time.sleep(0.4)
socket.socket(socket.AF_UNIX).bind(args[args.index("-rfbunixpath") + 1])
socket.socket(socket.AF_UNIX).bind(os.environ["X11"] + "/X0")
fd = int(args[args.index("-displayfd") + 1])
os.write(fd, args[0][1:].encode() + b"\\n")
os.close(fd)
"""


def test_a_start_waits_for_xvnc_s_displayfd_and_runs_no_client_to_ask(tmp_path):
    """Xvnc writes its display's number to `-displayfd` once it takes clients. Over 15
    starts each, Openbox started 0.17 s after Xvnc on Firecracker and 0.01 s on Docker,
    against 0.23 and 0.11 s with an `xdotool` asked every 0.1 s. An Xvnc that ends
    unready ends the wait at once."""
    bin, log = tmp_path / "bin", tmp_path / "log"
    run, x11 = tempfile.mkdtemp(dir="/tmp"), tempfile.mkdtemp(dir="/tmp")
    bin.mkdir(), (tmp_path / "home").mkdir()
    (tmp_path / "xvnc.py").write_text(XVNC_STAND_IN)
    serve = f"{sys.executable} -c \"import socket; socket.socket(1).bind('{run}/b')\""
    stubs = {"id": "echo desktop", "pgrep": "exit 1", "xauth": "cat >/dev/null",
             "stat": "echo desktop:700", "xdotool": 'echo "xdotool $*" >>"$LOG"',
             "setsid": f'case "$1" in Xvnc) shift; exec {sys.executable} '
                       f'{tmp_path}/xvnc.py "$@" ;; python3) {serve}; mv {run}/b '
                       f'{run}/browser.sock ;; esac'}  # fmt: skip
    for name, body in stubs.items():
        (bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin / name).chmod(0o755)
    script = tmp_path / "hostbox-desktop"
    paths = "run=/run/hostbox-desktop home=/data/desktop x11=/tmp/.X11-unix"
    script.write_text(SCRIPT.replace("/tmp/.X0-lock", f"{tmp_path}/X0-lock")
                      .replace(paths, f"run={run} home={tmp_path}/home x11={x11}"))
    env = {"PATH": f"{bin}:/usr/bin:/bin", "LOG": str(log), "X11": x11}
    said = subprocess.run(["bash", str(script), "1280", "800"], env=env,
                          capture_output=True, timeout=20)  # fmt: skip
    assert said.returncode == 0, said.stderr
    assert "-displayfd" in log.with_suffix(".xvnc").read_text()
    assert not log.exists(), log.read_text()  # no xdotool asked
    assert os.stat(f"{x11}/X0").st_mode & 0o777 == 0o600
    assert os.stat(x11).st_mode & 0o777 == 0o700
    sockets = ("vnc.sock", "browser.sock")
    assert not [name for name in os.listdir(run) if name not in sockets]
    for name in sockets:
        os.unlink(f"{run}/{name}")
    os.unlink(f"{x11}/X0")
    began = time.monotonic()
    said = subprocess.run(["bash", str(script), "1280", "800"], env=env | {
        "XVNC_DIES": "1"}, capture_output=True, timeout=20)
    took = time.monotonic() - began
    assert said.returncode == 1 and b"Xvnc did not start" in said.stderr, said
    assert b"ends unready" in said.stderr and took < 3, took
    shutil.rmtree(run), shutil.rmtree(x11)
