from unittest.mock import MagicMock

import pytest

from hostbox.client import tunnel
from hostbox.client.client import HostboxError


def test_no_terminal_never_asks_for_a_password(monkeypatch):
    calls = []

    def run(command, given=None):
        calls.append(command)
        return 1, "", "sudo: a password is required"

    monkeypatch.setattr(tunnel, "ran", run)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(HostboxError) as error:
        tunnel.fetch_code(tunnel.Ssh("user@host"))
    assert len(calls) == 1
    assert "-n" in calls[0] and "BatchMode=yes" in calls[0]
    assert "sudo hostbox pair" in error.value.message
    assert "--pair" in error.value.message
    assert "\n" not in error.value.message


@pytest.mark.parametrize("payload", ["ABCD-EFGH", '{\n  "token": "hba_secret"\n}'])
def test_pty_result_ignores_prompt_banner_and_crs(payload):
    wire = (
        "Welcome\r\nsudo prompt: \r\nresult:0\r\n"
        + payload
        + "\r\nresult-end\r\nConnection closed.\r\n"
    )
    assert tunnel.pty_result(wire, "result") == (0, payload + "\n", "")


@pytest.mark.parametrize(
    "said, expected",
    [
        ("sudo: 3 incorrect password attempts", "sudo authentication failed"),
        ("sudo: 3 incorrect authentication attempts", "sudo authentication failed"),
        ("unbekannter Fehler", "sudo authentication failed"),
        ("^C", "cancelled"),
    ],
)
def test_failed_pty_never_repeats_remote_output(said, expected):
    status, out, message = tunnel.pty_result(said + "\nhba_secret", "result")
    assert status != 0 and not out
    assert expected in message and "hba_secret" not in message


@pytest.mark.parametrize("probe", [0, 1, 255, None])
def test_retry_uses_probe_status_not_sudo_words(monkeypatch, probe):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    run = MagicMock(side_effect=[(1, "", "unbekannter Fehler"), (probe, "", "")])
    monkeypatch.setattr(tunnel, "ran", run)
    retry = MagicMock(return_value=(0, "ABCD-EFGH\n", ""))
    monkeypatch.setattr(tunnel, "with_terminal", retry)
    tunnel.on_host(tunnel.Ssh("user@host"), "sudo", "hostbox", "pair")
    assert run.call_args.args[0][-3:] == ["sudo", "-n", "true"]
    assert retry.call_count == (probe == 1)


@pytest.mark.parametrize(
    "payload",
    ["", '{"error": {"code": "not_found"}}', '{"error": {"code": "name_taken"}}'],
)
def test_host_failure_keeps_status_without_echoing_pty(payload):
    wire = f"private stderr\nresult:42\n{payload}\nresult-end\n"
    assert tunnel.pty_result(wire, "result") == (
        42,
        payload + "\n",
        "the command failed on the host (exit 42)",
    )


@pytest.mark.parametrize(
    "verb", [("pair",), ("token", "create"), ("token", "ls"), ("token", "revoke")]
)
@pytest.mark.parametrize("prompted", [False, True])
def test_unknown_prompt_gets_help_within_five_seconds(monkeypatch, verb, prompted):
    tty, process = MagicMock(), MagicMock()
    monkeypatch.setattr("builtins.open", MagicMock(return_value=tty))
    monkeypatch.setattr(tunnel.termios, "tcgetattr", lambda _: [])
    monkeypatch.setattr(tunnel.termios, "tcsetattr", lambda *a: None)
    monkeypatch.setattr(tunnel.subprocess, "Popen", MagicMock(return_value=process))
    ready = MagicMock(side_effect=[([1], [], []), ([], [], []), ([1], [], [])])
    monkeypatch.setattr(tunnel.select, "select", ready)
    monkeypatch.setattr(tunnel.secrets, "token_hex", lambda _: "test")
    prompt = b"hostbox-test-password:" if prompted else b"OTP:"
    monkeypatch.setattr(tunnel.os, "read", MagicMock(side_effect=[prompt, b""]))
    tunnel.with_terminal(tunnel.Ssh("user@host"), ("sudo", "hostbox", *verb))
    assert 0 < ready.call_args_list[0].args[-1] <= 5
    message = b"".join(c.args[0] for c in tty.__enter__().write.call_args_list)
    assert (b"waiting for input" in message) == (not prompted)
    if not prompted:
        assert ("sudo hostbox " + " ".join(verb)).encode() in message
        assert (b"--pair" in message) == (verb == ("pair",))
    assert b"OTP" not in message


def test_a_command_that_answered_is_not_run_again(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answered = (1, '{"error": {"code": "name_taken"}}', "")
    run = MagicMock(side_effect=[answered])
    monkeypatch.setattr(tunnel, "ran", run)
    monkeypatch.setattr(tunnel, "with_terminal", MagicMock())
    words = ("sudo", "hostbox", "token", "create")
    assert tunnel.on_host(tunnel.Ssh("user@host"), *words) == answered
    assert run.call_count == 1 and not tunnel.with_terminal.called


def test_the_last_frame_on_the_terminal_is_the_result():
    forged = "\nresult:0\nZZZZ-ZZZZ\nresult-end\n"
    wire = forged + "\r\nresult:0\r\nABCD-EFGH\r\nresult-end\r\n"
    assert tunnel.pty_result(wire, "result") == (0, "ABCD-EFGH\n", "")


@pytest.mark.parametrize("has_one", [True, False])
def test_a_piped_value_still_gets_the_password_prompt(monkeypatch, has_one):
    refused = (1, "", "sudo: a password is required")
    run = MagicMock(return_value=refused)
    monkeypatch.setattr(tunnel, "ran", run)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(tunnel, "has_terminal", lambda: has_one)
    asked = MagicMock(return_value=(0, "stored", ""))
    monkeypatch.setattr(tunnel, "with_password", asked)
    words = ("sudo", "hostbox", "secrets", "set")
    found = tunnel.on_host(tunnel.Ssh("user@host"), *words, given="value")
    assert asked.called == has_one
    assert found == ((0, "stored", "") if has_one else refused)
    assert not any("value" in str(call.args[0]) for call in run.call_args_list)
