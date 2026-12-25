import json
from io import StringIO
from types import SimpleNamespace

import pytest

from hostbox.cli.commands import confirmed, describe, table
from hostbox.cli.guest import line
from hostbox.cli.main import explain
from hostbox.cli.parser import build
from hostbox.cli.terminal import inert, legible, write
from hostbox.client.client import HostboxError, made_here

CLEAR = "\x1b[2J"
SHOWN = "\ufffd[2J"
EVIL = f"a{CLEAR}b"
OUTPUT = f"a{CLEAR}\tb\rc\x9b1Jd\n"
OUTPUT_SHOWN = f"a{SHOWN}\tb\ufffdc\ufffd1Jd\n"


@pytest.fixture
def machine(hostbox, tmp_path):
    assert hostbox("create", "--name", "t").returncode == 0
    note = tmp_path / "note"
    note.write_text(OUTPUT)
    assert hostbox("push", "t", str(note), "/data/home/note").returncode == 0
    assert hostbox("push", "t", str(note), f"/data/home/{EVIL}").returncode == 0
    return hostbox


def test_a_file_named_with_an_escape_lists_as_the_replacement(machine):
    for said in (machine("files", "t").stdout, machine.on_tty("files", "t")):
        assert f"/data/home/a{SHOWN}b" in said
        assert "\x1b" not in said


def test_a_file_name_cannot_forge_a_row(machine, tmp_path):
    forged = "/data/home/x\n0644 1 2026-01-01T00:00:00Z fake"
    source = tmp_path / "note"
    assert machine("push", "t", str(source), forged).returncode == 0
    rows = machine("files", "t").stdout.splitlines()
    assert len(rows) == 3
    assert not any(row.startswith("0644 1 ") for row in rows)


def test_json_keeps_the_name_and_cannot_drive_a_terminal(machine):
    said = machine("files", "t", "--json").stdout
    assert "\x1b" not in said
    assert f"/data/home/{EVIL}" in [e["path"] for e in json.loads(said)["entries"]]


def test_piped_output_is_byte_for_byte(machine):
    sent = OUTPUT.encode()
    assert machine.piped("exec", "t", "--", "cat", "/data/home/note") == sent
    said = machine.piped("exec", "t", "--stream", "--", "cat", "/data/home/note")
    assert said == sent
    assert machine.piped("files", "t", "/data/home/note") == sent
    assert machine.piped("run", "--", "echo", EVIL) == f"{EVIL}\n".encode()


@pytest.mark.parametrize("flags", [(), ("--stream",)])
def test_exec_on_a_terminal_replaces_controls_and_keeps_lines(machine, flags):
    words = ("exec", "t", *flags, "--", "cat", "/data/home/note")
    assert machine.on_tty(*words) == OUTPUT_SHOWN


@pytest.mark.parametrize("flags", [(), ("--stream",)])
def test_exec_with_raw_passes_a_terminal_the_bytes(machine, flags):
    words = ("exec", "t", "--raw", *flags, "--", "cat", "/data/home/note")
    assert machine.on_tty(*words) == OUTPUT


def test_a_stream_on_a_terminal_is_replaced():
    place = StringIO()
    place.isatty = lambda: True
    write(SimpleNamespace(raw=False), place, EVIL)
    assert place.getvalue() == f"a{SHOWN}b"


def test_a_stream_that_is_no_terminal_keeps_its_bytes():
    place = StringIO()
    write(SimpleNamespace(raw=False), place, EVIL)
    assert place.getvalue() == EVIL


def test_run_on_a_terminal_replaces_and_raw_does_not(machine):
    assert machine.on_tty("run", "--", "echo", EVIL) == f"a{SHOWN}b\n"
    assert machine.on_tty("run", "--raw", "--", "echo", EVIL) == f"{EVIL}\n"


def test_a_text_file_on_a_terminal_replaces_and_raw_does_not(machine):
    assert machine.on_tty("files", "t", "/data/home/note") == OUTPUT_SHOWN
    assert machine.on_tty("files", "t", "/data/home/note", "--raw") == OUTPUT


@pytest.mark.parametrize("flags", [(), ("-f",)])
def test_a_job_log_on_a_terminal_replaces_and_raw_does_not(machine, flags):
    id = machine("jobs", "start", "t", "--", "echo", EVIL).stdout.split()[0]
    words = ("jobs", "logs", "t", id, *flags)
    assert machine(*words).stdout == f"{EVIL}\n"
    assert machine.on_tty(*words) == f"a{SHOWN}b\n"
    assert machine.on_tty(*words, "--raw") == f"{EVIL}\n"


def test_labels_cannot_drive_a_terminal_from_a_row(machine):
    assert machine("set", "t", "--meta", f"k={EVIL}").returncode == 0
    said = machine("get", "t").stdout
    assert f"k=a{SHOWN}b" in said
    assert "\x1b" not in said


def test_every_control_character_goes_and_text_stays():
    controls = "".join(map(chr, [*range(0x20), *range(0x7F, 0xA0)]))
    assert inert(controls) == "\ufffd" * len(controls)
    assert legible("\t\n\r\x7f") == "\t\n\ufffd\ufffd"
    assert inert("héllo 日本 🙂 ~") == "héllo 日本 🙂 ~"


def test_a_table_keeps_its_columns_and_its_rows():
    assert table([("a\nb", "c"), ("long", "d")]) == "a\ufffdb   c\nlong  d"


def test_an_error_is_one_inert_line():
    said = explain(HostboxError(made_here("internal", f"{EVIL}\nforged", False)))
    assert said == f"hostbox: a{SHOWN}b\ufffdforged (internal)"


def test_an_operation_row_is_one_inert_line():
    operation = {"createdAt": "now", "type": "start", "state": "failed", "id": "op_1"}
    said = line(operation | {"error": {"message": f"{EVIL}\nforged"}})
    assert said == f"now start failed op_1 a{SHOWN}b\ufffdforged"


def test_the_last_error_of_a_machine_stays_on_its_row():
    machine = {
        "name": "t", "id": "m", "state": "error", "operationId": None,
        "template": {"id": "base", "version": "1"}, "priority": "batch",
        "spec": {"vcpus": 1, "memMiB": 1, "persistentDiskGiB": 1}, "metadata": {},
        "idleAction": "none", "maxRunMinutes": 1, "deleteAt": None,
        "lastError": {"code": "internal", "message": f"{EVIL}\nforged",
                      "at": "2026-01-02T03:04:05Z"},
    }  # fmt: skip
    said = f"2026-01-02 03:04:05 UTC: a{SHOWN}b\ufffdforged (internal)"
    assert said in describe(machine)


@pytest.mark.parametrize(
    "said",
    [["files", "t", f"--unexpected-{CLEAR}"], ["push", "t", f"/no/such/{CLEAR}"]],
)
def test_a_parser_error_cannot_drive_a_terminal(said, capsys):
    with pytest.raises(SystemExit):
        args = build().parse_args(said)
        args.run(None, args)
    assert "\x1b" not in capsys.readouterr().err


def test_the_delete_prompt_cannot_drive_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda: "n")
    assert not confirmed(SimpleNamespace(yes=False), EVIL)
    asked = capsys.readouterr().err
    assert "Delete " in asked and CLEAR not in asked
