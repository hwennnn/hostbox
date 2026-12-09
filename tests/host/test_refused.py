import socket
from dataclasses import replace

import pytest
from install_fakes import FACTS
from test_checks import READY, row
from test_probe import LINUX, facts, write

from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.down import why_down
from hostbox.host.units import REFUSED

REASON = (
    "/etc/hostbox/config.toml is missing: run sudo hostbox host install "
    "--from RELEASE, which writes it again"
)
RUNNING = ("active", "running", "success", 0, 0)
REFUSAL = ("failed", "failed", "exit-code", 1, REFUSED)
CRASH = ("activating", "auto-restart", "core-dump", 3, 11)
GAVE_UP = ("failed", "failed", "start-limit-hit", 1, 1)
STOPPED = ("inactive", "dead", "success", 0, 0)


def unasked(argv):
    raise Failed(f"{argv} is not a read this needs")


def systemd(unit, journal=f"nft: nothing\nhostbox: {REASON}\n", rest=unasked):
    active, sub, result, code, status = unit
    shown = (
        f"ActiveState={active}\nSubState={sub}\nResult={result}\n"
        f"ExecMainCode={code}\nExecMainStatus={status}\nInvocationID=abc1\n"
    )

    def run(argv):
        argv = tuple(argv)
        if argv[:3] == ("systemctl", "show", "hostboxd"):
            return shown
        if argv[0] == "journalctl" and "_SYSTEMD_INVOCATION_ID=abc1" in argv:
            return journal
        return rest(argv)

    return run


def test_a_refusal_says_its_line_and_that_it_stays_down():
    said = why_down(systemd(REFUSAL), root=True)
    assert said == f"hostboxd refused to start, and stays down until started: {REASON}"


def test_without_root_a_refusal_says_to_read_it_with_sudo():
    said = why_down(systemd(REFUSAL, journal=""), root=False)
    assert said.startswith("hostboxd refused to start") and "with sudo" in said


def test_a_refusal_the_journal_no_longer_holds_names_the_journal():
    said = why_down(systemd(REFUSAL, journal="\n"), root=True)
    assert "journalctl -u hostboxd" in said


@pytest.mark.parametrize(
    ("unit", "words"),
    [
        (RUNNING, None),
        (CRASH, "hostboxd ended on SIGSEGV, and systemd starts it again"),
        (GAVE_UP, "hostboxd failed (start-limit-hit); journalctl -u hostboxd"),
        (STOPPED, "hostboxd was stopped: it starts at boot, or with sudo systemctl"),
    ],
)
def test_a_crash_a_stop_and_a_running_hostboxd_say_something_else(unit, words):
    said = why_down(systemd(unit), root=True)
    assert (said or None) == words or said.startswith(words)
    assert "\n" not in said and "refused" not in said


def status_of(box, machine, monkeypatch, capsys, unit):
    run = systemd(unit, rest=machine)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: FACTS)
    monkeypatch.setattr("hostbox.cli.host.target", lambda: replace(box, run=run))
    monkeypatch.setattr("hostbox.host.install.os.geteuid", lambda: 0)
    assert main(["host", "status"]) == 0
    return capsys.readouterr().out


def test_status_says_why_hostboxd_is_not_running(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    assert "refused" not in status_of(box, machine, monkeypatch, capsys, RUNNING)
    machine.running = False
    said = status_of(box, machine, monkeypatch, capsys, REFUSAL)
    line = f"hostboxd refused to start, and stays down until started: {REASON}"
    assert f"hostboxd not running.\n{line}\nPool:" in said
    for torn in (b"\xff\xfe", b"runtime = "):
        box.at(host.CONFIG).write_bytes(torn)
        assert line in status_of(box, machine, monkeypatch, capsys, REFUSAL)
    crashed = status_of(box, machine, monkeypatch, capsys, CRASH)
    assert "ended on SIGSEGV, and systemd starts it again" in crashed
    assert "was stopped" in status_of(box, machine, monkeypatch, capsys, STOPPED)


def test_doctor_says_why_an_installed_hostboxd_is_not_running():
    installed = replace(READY, install_id="0b9c")
    assert "refused" not in row(installed, "Existing install").said
    line = f"hostboxd refused to start, and stays down until started: {REASON}"
    found = row(replace(installed, hostboxd=line), "Existing install")
    assert found.said == f"install 0b9c; {line}" and found.verdict.value == "warn"


def probing(unit):
    return systemd(unit, rest=lambda argv: LINUX.get(" ".join(argv), ""))


def test_the_probe_reads_why_on_an_installed_host(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as held:
        closed = held.getsockname()[1]
    assert facts(tmp_path, closed, probing(REFUSAL)).hostboxd == ""
    write(tmp_path, "etc/hostbox/install_id", "0b9c\n")
    assert facts(tmp_path, closed, probing(REFUSAL)).hostboxd.endswith(REASON)
    assert facts(tmp_path, closed, probing(RUNNING)).hostboxd == ""


ENGINE = (
    "Docker refuses hostbox's Engine API 1.44 (client version 1.44 is too new. "
    "Maximum supported API version is 1.41): run a Docker Engine that serves API "
    "1.44, as Docker Engine 25 and newer do"
)
RETRYING = ("activating", "auto-restart", "exit-code", 1, 1)


def test_an_engine_refusal_is_the_line_status_and_doctor_say(tmp_path):
    journal = f"hostbox: {ENGINE}\n"
    said = why_down(systemd(REFUSAL, journal=journal), root=True)
    assert said == f"hostboxd refused to start, and stays down until started: {ENGINE}"
    write(tmp_path, "etc/hostbox/install_id", "0b9c\n")
    probed = systemd(REFUSAL, journal, lambda argv: LINUX.get(" ".join(argv), ""))
    with socket.create_server(("127.0.0.1", 0)) as held:
        closed = held.getsockname()[1]
    assert facts(tmp_path, closed, probed).hostboxd == said
    out_of_reach = why_down(systemd(RETRYING, "hostbox: cannot reach Docker"), True)
    assert out_of_reach == "hostboxd exited with status 1, and systemd starts it again"
