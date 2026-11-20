import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parents[2]
JOURNEY = ROOT / "scripts/journey.sh"
SCRIPTS = (JOURNEY, *ROOT.glob("scripts/lima/busy-server*.sh"))


def test_the_busy_server_scripts_parse():
    assert len(SCRIPTS) == 3
    for script in SCRIPTS:
        done = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        assert done.returncode == 0, (script.name, done.stderr)


def test_the_journey_lists_every_step_it_runs():
    help = ["sh", str(JOURNEY), "--help"]
    done = subprocess.run(help, capture_output=True, text=True)
    assert done.returncode == 0
    listed = re.findall(r"^  (\w+) ", done.stdout, re.M)
    run = re.findall(r"^step (\w+) ", JOURNEY.read_text(), re.M)
    assert run and run == [x for x in listed if x in run], (listed, run)
    assert set(run) == set(listed)


STUB = """
import json, os, sys
from pathlib import Path
state, race = Path(os.environ["STUB_STATE"]), os.environ["STUB_RACE"]
tokens = json.loads((state / "tokens.json").read_text())
args = sys.argv[1:]
def pair(name):
    tokens.append({"id": name, "name": name, "revokedAt": None, "lastUsedAt": None})
def use(name):
    for x in tokens:
        x["lastUsedAt"] = x["lastUsedAt"] or (x["name"] == name and "now") or None
if args[0] == "connect":
    pair("paired-MINE")
    if race in ("connect", "used"):
        pair("paired-OTHER")
elif args == ["ls"]:
    use("paired-MINE")
    if race == "used":
        use("paired-OTHER")
elif args[:2] == ["token", "ls"]:
    print(json.dumps({"tokens": tokens}))
elif args[:2] == ["token", "create"]:
    if race == "after" and len(tokens) == 2:
        pair("paired-OTHER")
    pair(args[2])
    print(json.dumps({"token": "hba_stub"}))
elif args[:2] == ["token", "revoke"]:
    for x in tokens:
        x["revokedAt"] = x["revokedAt"] or (x["name"] == args[2] and "now") or None
else:
    sys.exit(1)
(state / "tokens.json").write_text(json.dumps(tokens))
"""


def journey_against_a_stub(tmp_path, race):
    bin = tmp_path / "bin"
    bin.mkdir(parents=True)
    (bin / "hostbox").write_text(f"#!{sys.executable}\n{STUB}")
    (bin / "hostbox").chmod(0o755)
    theirs = {"id": "t", "name": "theirs", "revokedAt": None, "lastUsedAt": None}
    (tmp_path / "tokens.json").write_text(json.dumps([theirs]))
    path = f"{bin}:{Path(sys.executable).parent}:{os.environ['PATH']}"
    env = os.environ | {"PATH": path, "STUB_STATE": str(tmp_path), "STUB_RACE": race}
    done = subprocess.run(
        ["sh", str(JOURNEY), "host"], capture_output=True, text=True, env=env
    )
    tokens = json.loads((tmp_path / "tokens.json").read_text())
    return done, {x["name"] for x in tokens if x["revokedAt"]}


def test_a_token_first_used_beside_its_own_fails_connect_and_revokes_nothing(
    tmp_path,
):
    done, revoked = journey_against_a_stub(tmp_path, "used")
    assert revoked == set()
    assert done.returncode == 1, done.stdout + done.stderr
    assert "FAILED" in done.stdout and "paired-MINE paired-OTHER" in done.stdout
    assert "made nothing; removed nothing" in done.stdout


def test_a_pairing_during_or_after_connect_keeps_its_token(tmp_path):
    for race in ("connect", "after"):
        done, revoked = journey_against_a_stub(tmp_path / race, race)
        assert done.returncode == 1, done.stdout + done.stderr
        assert "FAILED" in done.stdout.split("\n")[2], done.stdout
        journeys = {x for x in revoked if x.startswith("journey-")}
        assert {"paired-MINE", *journeys} == revoked
        assert len(revoked) == 3 and "paired-OTHER" not in revoked


def rules(*lines, docker="/web 172.17.0.2"):
    script = (ROOT / "scripts/lima/busy-server.sh").read_text()
    common = re.search(r"^common\(\) \{\n.*?<<'EOF'\n(.*?)^EOF$", script, re.S | re.M)
    saved = "\n".join(lines) + "\nCOMMIT\n"
    with tempfile.TemporaryDirectory() as bin:
        fake = Path(bin, "docker")
        fake.write_text(f'#!/bin/sh\n[ "$1" = ps ] && echo a || echo "{docker}"\n')
        fake.chmod(0o755)
        run = ["bash", "-c", f"PATH={bin}:$PATH\n{common[1]}\nrules ip4"]
        return subprocess.run(run, input=saved, capture_output=True, text=True).stdout


def test_the_snapshot_keeps_rule_order_but_where_docker_reorders():
    accept, drop = "-A INPUT -s 192.0.2.1/32 -j ACCEPT", "-A INPUT -j DROP"
    assert rules("*filter", accept, drop) != rules("*filter", drop, accept)
    accept, drop = "-A DOCKER-USER -s 192.0.2.1/32 -j ACCEPT", "-A DOCKER-USER -j DROP"
    assert rules("*filter", accept, drop) != rules("*filter", drop, accept)
    a, b = "-A DOCKER -d 172.17.0.2/32 -j ACCEPT", "-A DOCKER -d 172.17.0.3/32 -j DROP"
    assert rules("*filter", a, b) == rules("*filter", b, a)
    mine = "-A PREROUTING -s 192.0.2.1/32 -j NOTRACK"
    x = "-A PREROUTING -d 172.17.0.2/32 ! -i docker0 -j DROP"
    y = "-A PREROUTING -d 172.18.0.3/32 ! -i br-be90fe7aeda4 -j DROP"
    assert rules("*raw", mine, x, y) == rules("*raw", mine, y, x)
    assert rules("*raw", mine, x, y) != rules("*raw", x, mine, y)
    x = "-A POSTROUTING -s 169.254.169.0/24 ! -o br-5834b4bb2a2d -j MASQUERADE"
    y = "-A POSTROUTING -s 172.17.0.0/16 ! -o docker0 -j MASQUERADE"
    assert rules("*nat", x, y) == rules("*nat", y, x)


def test_an_address_reads_as_a_container_only_in_dockers_chains():
    def to(chain, address, docker="/web 172.17.0.2"):
        rule = f"-A {chain} -d {address}/32 -p tcp -j ACCEPT"
        return rules("*filter", rule, docker=docker)

    assert to("INPUT", "172.17.0.2") != to("INPUT", "172.99.0.9")
    assert to("DOCKER", "172.17.0.2") != to("DOCKER", "172.99.0.9")
    assert "-d container/web/32" in to("DOCKER", "172.17.0.2")
    moved = to("DOCKER", "172.17.0.5", "/web 172.17.0.5")
    assert moved == to("DOCKER", "172.17.0.2")


def allowlist_with(answers):
    body = re.search(r"^allowlist\(\) \{\n.*?^\}\n", JOURNEY.read_text(), re.M | re.S)
    stubs = """
n=1 secret=S value=VALUE target=t port=80
as_all() { :; }; track() { :; }; drop() { :; }
want() { [ "$1" = "$2" ]; }
ssh() { echo "10.0.0.1 10.0.0.2 fd00::1"; }
in_guest() {
    case "$2" in for*) printf '%b' "$ANSWERS" ;; env*) echo env ;; *) echo 200:5 ;; esac
}
"""
    script = stubs + body.group(0) + "allowlist\n"
    env = os.environ | {"ANSWERS": answers}
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env)


def test_the_allowlist_step_fails_on_any_address_that_answers():
    closed = "example.com 000:0\\n169.254.169.254 403:0\\n"
    closed += "10.0.0.1 000:0\\n10.0.0.2 000:0\\n"
    assert allowlist_with(closed).returncode == 0
    done = allowlist_with(closed.replace("10.0.0.2 000:0", "10.0.0.2 200:612"))
    assert done.returncode == 1 and "10.0.0.2 200:612" in done.stdout
    assert allowlist_with("").returncode == 1
