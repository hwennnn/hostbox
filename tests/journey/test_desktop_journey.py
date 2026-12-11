import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
import zlib
from functools import partial
from pathlib import Path
from types import SimpleNamespace as Client

from desktop_journey import HOME, STEPS, Refused, run

ROWS = b"".join(b"\0" + bytes(range(x % 7, 240, 2)) for x in range(64))
PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 120, 64) + bytes(9)
PNG += struct.pack(">I", len(ROWS := zlib.compress(ROWS))) + b"IDAT" + ROWS + bytes(4)


class Guest:
    """A desktop machine whose browser does what the page asks, as the real one."""

    def __init__(self, desktop=True, keeps_cookie=True, refused=None):
        self.desktop, self.keeps_cookie, self.calls = desktop, keeps_cookie, []
        self.refused = refused
        self.files, self.jar, self.field = {f"{HOME}/port": "4242"}, None, None

    def tool(self, scope: str, name: str, /, **a):
        self.calls.append(name)
        log, cmd, said = f"{HOME}/log", a.get("cmd", ""), ""
        if scope == "two":
            raise Refused(json.dumps({"code": "not_found"}))
        if name == "list_templates":
            return {"templates": [{"id": "desktop", "desktop": self.desktop}]}
        if name == "create_machine" and self.refused:
            raise Refused("create_machine: refused", self.refused)
        if name == "create_machine":
            return {"id": "m_1", "name": a["name"], "state": "running"}
        if name == "get_operation":
            return {"id": "op_1", "machineId": "m_1", "state": "failed"}
        if name == "desktop_start":
            return {"width": 120, "height": 64}
        if name == "desktop_screenshot":
            return PNG
        if name == "start_job":  # the page's server writes its port as it starts
            self.files[f"{HOME}/port"] = "4242"
        if name == "write_file":
            self.files[a["path"]] = a["content"]
        if name == "read_file":
            return {"guestOutput": {"content": self.files[a["path"]]}}
        if name == "exec" and cmd.startswith("cat "):
            said = self.files.get(cmd[4:], "")
        elif name == "exec" and cmd.startswith("rm -f "):
            said = self.files.pop(cmd[6:], "") and ""
        elif name == "exec":
            self.files[f"{HOME}/out"] = self.files[f"{HOME}/in"].upper()
            said = cmd.split("echo ")[1] + "\n"
        self.jar = self.jar if name != "stop_machine" or self.keeps_cookie else None
        if name == "desktop_action":
            page = self.files.get(log, "")
            if a.get("keys") == ["Return"] and self.jar:
                page += f"visit {self.jar}\n"
            elif a.get("keys") == ["Return"]:
                self.jar, page = "journey=abc", page + "visit -\nset journey=abc\n"
            elif a["type"] == "click" and a["y"] < 32:
                self.field, page = "", page + "click\n"
            elif a["type"] == "click":
                page += f"line said {self.field}\n"
            elif a["type"] == "type" and self.field == "":
                self.field = a["text"]
            self.files[log] = page
        return {"guestOutput": {"stdout": said}, "machines": []}


def journey(guest: Guest, capsys) -> tuple[bool, list[str], list[str]]:
    clients = {s: Client(tool=partial(guest.tool, s)) for s in ("own", "two", "all")}
    records = []
    done = run("jr-desk-1", clients, records.append)
    return done, capsys.readouterr().out.splitlines(), records


def test_an_agent_drives_the_screen_and_its_login_outlives_a_stop(capsys):
    done, lines, records = journey(Guest(), capsys)
    assert done and all(line.startswith("ok") for line in lines), lines
    assert tuple(line.split()[2].rstrip(":") for line in lines) == STEPS
    assert "first click landed" in lines[4] and "said hb" in lines[5]
    assert records == ["made machine:m_1", "removed machine:m_1"]


def test_a_lost_login_fails_and_the_machine_is_still_deleted(capsys):
    guest = Guest(keeps_cookie=False)
    done, lines, records = journey(guest, capsys)
    assert not done and lines[7].startswith("FAILED") and "lost the login" in lines[7]
    assert lines[9].startswith("SKIPPED") and lines[10].startswith("ok")
    assert guest.calls[-1] == "delete_machine"
    assert records[-1] == "removed machine:m_1"


def test_a_host_without_the_desktop_template_says_so_and_makes_nothing(capsys):
    guest = Guest(desktop=False)
    done, lines, records = journey(guest, capsys)
    assert not done and records == [] and "create_machine" not in guest.calls
    assert lines[0].startswith("SKIPPED") and "template build desktop" in lines[0]
    assert all(line.startswith("SKIPPED") for line in lines)


def test_the_shell_defines_each_step_before_it_runs_it():
    shell = (Path(__file__).parents[2] / "scripts/journey.sh").read_text()
    for called in re.finditer(r'^ *step (?:"[^"]*"|\S+) (\w+)$', shell, re.M):
        assert f"\n{called[1]}() {{" in shell[: called.start()], called[0]


def test_a_create_refused_before_its_operation_deletes_nothing_of_that_name(capsys):
    guest = Guest(refused={"code": "already_exists", "operationId": None})
    done, lines, records = journey(guest, capsys)
    assert not done and lines[0].startswith("FAILED") and records == []
    assert guest.calls == ["list_templates", "create_machine"], guest.calls


def test_a_create_that_fails_after_its_operation_began_deletes_its_machine(capsys):
    guest = Guest(refused={"code": "start_failed", "operationId": "op_1"})
    done, lines, records = journey(guest, capsys)
    assert not done and lines[0].startswith("FAILED")
    assert records == ["made machine:m_1", "removed machine:m_1"]
    assert guest.calls[-2:] == ["get_operation", "delete_machine"], guest.calls


# hostbox mcp on stdio, whose machine is made and whose screen never starts.
MCP = """import json, sys
for line in sys.stdin:
    ask = json.loads(line)
    name = ask.get("params", {}).get("name")
    if name == "desktop_start":
        sys.exit(sys.stdin.read())
    said = {"list_templates": {"templates": [{"id": "desktop", "desktop": True}]},
            "create_machine": {"id": "m_1", "name": "jr-desk-1"}}.get(name, {})
    text = {"content": [{"type": "text", "text": json.dumps(said)}]}
    if "id" in ask:
        print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": text}), flush=True)
"""


def test_the_record_of_a_create_is_on_disk_before_the_journey_is_killed(tmp_path):
    (bin := tmp_path / "bin").mkdir()
    (bin / "hostbox").write_text(f"#!{sys.executable}\n{MCP}")
    (bin / "hostbox").chmod(0o755)
    record, script = tmp_path / "record", Path(__file__).with_name("desktop_journey.py")
    env = os.environ | {f"JOURNEY_{s}": "hba_x" for s in ("OWN", "TWO", "ALL")}
    env |= {"PATH": f"{bin}:{env['PATH']}", "JOURNEY_RECORD": str(record)}
    run = [sys.executable, script, "jr-desk-1"]
    journey = subprocess.Popen(run, env=env, stdout=subprocess.PIPE)
    for _ in range(100):
        if journey.poll() is None and record.exists() and record.read_text():
            break
        time.sleep(0.1)
    journey.send_signal(signal.SIGTERM)
    assert journey.wait(10) == -signal.SIGTERM
    assert record.read_text() == "made machine:m_1\n"


def test_journey_sh_names_the_machine_by_its_journey_after_earlier_steps(tmp_path):
    script = (Path(__file__).parents[2] / "scripts/journey.sh").read_text()
    shell = "".join(re.search(rf"\n({f}\(\) .*?\n\}}\n)", script, re.S)[1]
                    for f in ("step", "desktop"))  # fmt: skip
    stubs = (f"home={tmp_path} desktop=browser name=jr-web n=1 target=h own= all=\n"
             "now() { echo 0; }\ntokens() { :; }\ntrack() { :; }\nhb() { :; }\n"
             "token_of() { :; }\npython3() { echo \"machine $2\" >&2; }\n")
    run = subprocess.run(["sh", "-c", shell + stubs + "step token tokens\ndesktop"],
                         capture_output=True, text=True)  # fmt: skip
    assert run.stderr == "machine jr-web-1\n", run.stdout + run.stderr
