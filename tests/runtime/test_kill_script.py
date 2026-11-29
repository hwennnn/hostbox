import subprocess

from hostbox.runtime import base

# Each kill is written down, and the first one ends every process of the table.
KILL = 'kill() { echo "$*" >> "$LOG"; rm -rf "$PROC"/*; }\n'


def killed(tmp_path, table, *leaders):
    """The kills the script sends against a stand-in /proc of (pid, name, group,
    environment) rows, in which a process cannot pick its own stat's fields."""
    proc = tmp_path / "proc"
    for pid, name, group, environ in table:
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "environ").write_bytes(environ)
        stat = f"{pid} ({name}) S 1 {group} {group} 0 -1 4194560 90 0 0 0\n"
        (proc / str(pid) / "stat").write_text(stat)
    script = KILL + base.KILL_BY_TOKEN.replace("/proc/", f"{proc}/")
    env = {"LOG": str(tmp_path / "log"), "PROC": str(proc), "PATH": "/usr/bin:/bin"}
    argv = [*base.SHELL, script, "tok", *leaders]
    ran = subprocess.run(argv, env=env, timeout=10, capture_output=True, check=False)
    assert ran.returncode == 0, ran.stderr
    log = tmp_path / "log"
    sent = log.read_text().split() if log.exists() else []
    return sorted({word for word in sent if word not in ("-9", "--")})


def test_a_name_cannot_forge_the_group_the_kill_reads(tmp_path):
    table = [
        (101, "x) S 1 202\n", 101, b"HOSTBOX_EXEC=tok\0"),
        (202, "other", 202, b"HOSTBOX_EXEC=other\0"),
    ]
    assert killed(tmp_path, table) == ["-101", "101"]


def test_a_newline_in_a_leaders_name_still_finds_its_group(tmp_path):
    assert killed(tmp_path, [(101, "sleep\nx", 101, b"")], "101") == ["-101", "101"]


def test_parentheses_in_a_name_leave_the_fields_after_the_last(tmp_path):
    table = [(101, "(a) (b)", 101, b"A=1\0HOSTBOX_EXEC=tok\0")]
    assert killed(tmp_path, table) == ["-101", "101"]


def test_only_the_whole_entry_carries_the_token(tmp_path):
    near = b"XHOSTBOX_EXEC=tok\0A=HOSTBOX_EXEC=tok\0HOSTBOX_EXEC=tok2\0"
    near += b"HOSTBOX_EXEC=to\0HOSTBOX_EXEC=tok \0"
    assert killed(tmp_path, [(101, "sleep", 101, near)]) == []


def test_a_group_is_a_plain_pid_over_one(tmp_path):
    table = [(pid, "sleep", pid, b"") for pid in (1, 5, 7)]
    assert killed(tmp_path, table, "1", "0", "-5", "05", "7 5", "+5", "x", "") == []
    assert base.kill_by_token("tok", "17", "1 7", "-1", "") == base.kill_by_token(
        "tok", "17"
    )
