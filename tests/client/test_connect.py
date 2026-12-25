import io
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from pathlib import Path
from threading import Barrier, BrokenBarrierError
from time import monotonic, sleep

import httpx
import pytest
from cli_rig import CLOSED, FIRST_RUN, Rig
from test_open import browser_at, followed

from hostbox.cli.connect import default_name, paired
from hostbox.cli.main import main
from hostbox.cli.parser import build
from hostbox.client import tunnel
from hostbox.client.client import Client, HostboxError
from hostbox.client.hosts import chosen, client_at, load, reach, save
from hostbox.client.tunnel import Ssh, parse_ssh, tunnel_command
from hostbox.dirs import Dirs

TOKEN = "hba_" + "a" * 43
FAKE_SSH = Path(__file__).with_name("fake_ssh.py")
ALONE = ["-o", "ControlMaster=no", "-o", "ControlPath=none"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def remote(tmp_path_factory):
    rig = Rig(tmp_path_factory.mktemp("host")).up()
    yield rig
    rig.stop()


@pytest.fixture
def ssh(remote, tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("bin")
    wrapper = folder / "ssh"
    command = shlex.join([sys.executable, str(FAKE_SSH)])
    wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    wrapper.chmod(0o755)
    log = folder / "ssh.log"
    there = tmp_path_factory.mktemp("host-bin")
    (there / "sudo").write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
    hostbox = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m hostbox "$@"\n'
    (there / "hostbox").write_text(hostbox)
    for each in there.iterdir():
        each.chmod(0o755)
    monkeypatch.setenv("FAKE_SSH_BIN", str(there))
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.setenv("FAKE_SSH_URL", remote.url)
    monkeypatch.setenv("FAKE_SSH_HOME", str(remote.home))
    return log


def ran(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def gone(pid):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        sleep(0.02)
    return False


def test_ssh_target_builds_the_tunnel_command():
    assert tunnel_command(parse_ssh("ssh://user@host"), "/private/tunnel") == [
        "ssh", "-N", "-L", "/private/tunnel:127.0.0.1:8817",
        "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15", *ALONE,
        "user@host",
    ]  # fmt: skip
    with_port = tunnel_command(parse_ssh("ssh://user@host:2222"), "/private/tunnel")
    assert with_port[-3:] == ["-p", "2222", "user@host"]
    assert parse_ssh("ssh://devbox") == Ssh("devbox")
    assert parse_ssh("ssh://u@MyBox") == Ssh("u@MyBox")
    assert parse_ssh("ssh://u@[::1]:2222") == Ssh("u@::1", 2222)


@pytest.mark.parametrize(
    "target",
    [
        "ssh://-oProxyCommand=x@host", "ssh://user@-oProxyCommand=x", "ssh://-host",
        "ssh://user:secret@host", "ssh://user@host/path", "ssh://user@host?x=1",
        "ssh://user@ho st", "ssh://user@host;id", "ssh://", "ssh://user@host:port",
    ],
)  # fmt: skip
def test_a_target_cannot_be_an_option_or_carry_a_secret(target):
    with pytest.raises(ValueError):
        parse_ssh(target)


def test_a_saved_host_is_private_and_atomic(home):
    save("devbox", "https://devbox.example", "hbo_x", "install-1")
    path = home / ".hostbox/hosts/devbox.toml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    path.chmod(0o644)
    save("devbox", "https://devbox.example", 'hbo_"\n', "install-1")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load("devbox")["token"] == 'hbo_"\n'
    assert [p.name for p in path.parent.iterdir()] == ["devbox.toml"]


def test_a_saved_host_is_synced_before_and_after_its_rename(home, synced):
    save("devbox", "https://devbox.example", "hbo_x", "install-1")
    assert synced == ["fsync file", "rename", "fsync folder"]


@pytest.mark.parametrize("name", ["../evil", "a/b", "", ".hidden", "-x", "a\nb"])
def test_a_host_name_cannot_leave_the_folder(home, name):
    with pytest.raises(HostboxError) as refused:
        load(name)
    assert refused.value.status == 400
    with pytest.raises(HostboxError):
        save(name, "https://x", "hbo_x", "i")
    assert not (home / ".hostbox").exists()


def test_an_unknown_host_says_how_to_add_it(home):
    with pytest.raises(HostboxError) as refused:
        load("nowhere")
    assert refused.value.status == 404
    assert "hostbox connect" in refused.value.message


def test_with_no_host_the_client_comes_from_the_environment(home, monkeypatch):
    monkeypatch.setenv("HOSTBOX_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_env")
    with reach(None) as client:
        assert (client.url, client.token) == ("http://127.0.0.1:9", "hbo_env")


def test_a_saved_host_beats_the_environment(home, monkeypatch):
    monkeypatch.setenv("HOSTBOX_URL", CLOSED)
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_env")
    save("devbox", "https://devbox.example", "hbo_saved", "i")
    with reach("devbox") as client:
        assert (client.url, client.token) == ("https://devbox.example", "hbo_saved")


def test_the_token_is_in_the_config_directory(home, monkeypatch):
    monkeypatch.delenv("HOSTBOX_TOKEN", raising=False)
    install = Dirs(home / "etc", home / "var", home / "run")
    monkeypatch.setattr("hostbox.dirs.INSTALL", install)
    assert Client.from_env().token is None
    (home / ".hostbox").mkdir()
    monkeypatch.setattr("hostbox.client.client.holder", lambda _: 42)
    (home / ".hostbox/hostboxd.pid").write_text("42")
    (home / ".hostbox/hostboxd.url").write_text(CLOSED)
    (home / ".hostbox/token").write_text("hbo_mine")
    assert Client.from_env().token == "hbo_mine"
    install.config.mkdir()
    assert Client.from_env().token is None
    install.run.mkdir()
    (install.run / "hostboxd.pid").write_text("42")
    (install.run / "hostboxd.url").write_text(CLOSED)
    (install.config / "token").write_text("hbo_installed\n")
    assert Client.from_env().token == "hbo_installed"
    monkeypatch.setenv("HOSTBOX_TOKEN", " hbo_env\n")
    assert Client.from_env().token == "hbo_env"


def test_client_sends_the_loopback_host_header(remote, ssh):
    token = (remote.home / ".hostbox/token").read_text()
    with client_at("ssh://user@host", token) as client:
        assert client._http.headers["host"] == "127.0.0.1:8817"
        assert client.machines() == []


def test_the_tunnel_opens_on_first_use_and_closes_after(remote, ssh):
    token = (remote.home / ".hostbox/token").read_text()
    with client_at("ssh://user@host", token) as client:
        assert not ssh.exists()
        client.machines()
        client.machines()
        (one,) = ran(ssh)
    assert gone(one["pid"])
    assert one["quiet"]
    assert token not in json.dumps(one)


def test_the_tunnel_has_no_port_for_another_process_to_take(remote, ssh):
    token = (remote.home / ".hostbox/token").read_text()
    with client_at("ssh://user@host", token) as client:
        client.machines()
        (one,) = ran(ssh)
        forward = Path(one["argv"][one["argv"].index("-L") + 1].rsplit(":", 2)[0])
        assert forward.is_socket()
        assert stat.S_IMODE(forward.parent.stat().st_mode) == 0o700
    assert one["drained"]
    assert not forward.parent.exists()


def test_a_dead_tunnel_is_opened_again(remote, ssh):
    token = (remote.home / ".hostbox/token").read_text()
    with client_at("ssh://user@host", token) as client:
        client.machines()
        client._http._transport.process.kill()
        client._http._transport.process.wait()
        assert client.machines() == []
    assert len(ran(ssh)) == 2


def test_ssh_failing_says_why(ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_REFUSES", "Permission denied (publickey).")
    with client_at("ssh://user@host", "hbo_x") as client:
        with pytest.raises(HostboxError) as refused:
            client.request("POST", "/v1/machines", body={})
    assert refused.value.code == "host_unavailable"
    assert "Permission denied (publickey)." in refused.value.message


def test_an_ssh_that_leaves_at_once_says_so(ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_LEAVES", "1")
    with client_at("ssh://user@host", "hbo_x") as client:
        with pytest.raises(HostboxError) as refused:
            client.machines()
    assert "ssh to user@host: ssh exited at once with status 0" in str(refused.value)
    assert "()" not in refused.value.message and ": )" not in refused.value.message



def test_no_ssh_shares_a_connection_the_client_config_made(ssh, monkeypatch):
    sudo = Path(os.environ["FAKE_SSH_BIN"], "sudo")
    # Refusing -n sends on_host down the probe and on to the password paths.
    script = '#!/bin/sh\ncase $1 in -n) exit 1;; -p) shift 2;; esac\nexec "$@"\n'
    sudo.write_text(script)
    monkeypatch.setenv("FAKE_SSH_QUIET", "1")
    monkeypatch.setattr(tunnel, "getpass", lambda _: "password")
    near, far = os.openpty()
    tty = lambda *_, **__: os.fdopen(far, "r+b", 0)  # noqa: E731
    monkeypatch.setattr(tunnel, "open", tty, raising=False)
    with client_at("ssh://user@host", "hbo_x") as client, suppress(HostboxError):
        client.machines()
    words, here = ("sudo", "false", "now"), Ssh("user@host")
    tunnel.on_host(here, *words)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    tunnel.on_host(here, *words, given="value")
    tunnel.on_host(here, *words)
    os.close(near)
    runs = [run["argv"] for run in ran(ssh)]
    assert {argv[0] for argv in runs} == {"-N", "-T", "-tt"} and len(runs) == 8
    for argv in runs:
        at = argv.index("user@host")
        assert argv[at - 4 : at] == ALONE, argv


def test_no_ssh_on_the_path_is_a_clear_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with client_at("ssh://user@host", "hbo_x") as client:
        with pytest.raises(HostboxError) as refused:
            client.request("POST", "/v1/machines", body={})
    assert refused.value.code == "host_unavailable"
    assert "ssh" in refused.value.message


@pytest.fixture
def owner(tmp_path_factory, ssh):
    rig = Rig(tmp_path_factory.mktemp("laptop"))
    rig.env = lambda **extra: dict(os.environ) | {
        "HOME": str(rig.home), "HOSTBOX_URL": CLOSED,
    } | extra  # fmt: skip
    return rig


def named(answer):
    return json.loads(answer.stdout)["name"]


def test_connect_over_ssh_then_ls(owner, remote):
    joined = owner("connect", "ssh://user@host", "--name", "devbox", "--json")
    assert joined.returncode == 0, joined.stderr
    assert json.loads(joined.stdout)["mcp"] == {
        "command": "hostbox", "args": ["mcp", "--host", "devbox"],
    }  # fmt: skip
    assert remote("create", "--name", "t").returncode == 0
    listed = owner("ls", "--host", "devbox")
    assert listed.returncode == 0, listed.stderr
    assert "t" in listed.stdout
    assert owner("ls", HOSTBOX_HOST="devbox").returncode == 0
    assert owner("ls").returncode == 75


def test_token_is_never_printed(owner, remote, ssh):
    token = (remote.home / ".hostbox/token").read_text()
    answers = [
        owner("connect", "ssh://user@host", "--name", "a"),
        owner("connect", "ssh://user@host", "--name", "b", "--json"),
        owner("status", "--host", "a"),
        owner("get", "nothing", "--host", "a"),
    ]
    printed = "".join(a.stdout + a.stderr for a in answers)
    assert token not in printed
    assert token not in ssh.read_text()
    saved = (owner.home / ".hostbox/hosts/a.toml").read_text()
    assert "hbo_" not in saved and "hba_" in saved


def test_the_code_never_reaches_a_command_line(owner, remote, ssh):
    assert owner("connect", "ssh://user@host", "--name", "a").returncode == 0
    fetched, tunnel = sorted(ran(ssh), key=lambda run: "-N" in run["argv"])
    assert fetched["argv"] == [
        "-T", "-o", "BatchMode=yes", *ALONE, "user@host",
        "sudo", "-n", "hostbox", "pair", "--host=.",
    ]
    assert fetched["quiet"]
    assert "-N" in tunnel["argv"]
    assert not any(re.search(r"[0-9A-Z]{4}-[0-9A-Z]{4}", arg) for arg in tunnel["argv"])


def test_a_code_given_by_hand_skips_the_remote_command(owner, remote, ssh):
    code = remote("pair").stdout.strip()
    joined = owner("connect", "ssh://user@host", "--pair", code, "--name", "a")
    assert joined.returncode == 0, joined.stderr
    assert [run["argv"][0] for run in ran(ssh)] == ["-N"]
    assert code not in joined.stdout + joined.stderr


def test_a_failed_pair_on_the_host_saves_nothing_and_says_why(owner, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_REFUSES", "sudo: a terminal is required")
    joined = owner("connect", "ssh://user@host")
    assert joined.returncode != 0
    assert "sudo: a terminal is required" in joined.stderr
    assert "--pair" in joined.stderr
    assert not (owner.home / ".hostbox/hosts").exists()


def test_a_used_code_is_refused_and_saves_nothing(owner, remote):
    code = remote("pair").stdout.strip()
    assert owner("connect", "ssh://u@h", "--pair", code, "--name", "a").returncode == 0
    again = owner("connect", "ssh://u@h", "--pair", code, "--name", "b")
    assert again.returncode == 3
    assert not (owner.home / ".hostbox/hosts/b.toml").exists()


@pytest.mark.parametrize(
    "target",
    [
        "ssh://-oProxyCommand=x@host", "ssh://user:pw@host", "http://devbox",
        "https://", "https://user:pw@devbox", "https://devbox/path", "ftp://devbox",
        "devbox", "https://dev box", "https://devbox:port",
    ],
)  # fmt: skip
def test_connect_refuses_a_bad_target_before_it_runs_anything(owner, ssh, target):
    joined = owner("connect", target)
    assert joined.returncode == 2
    assert not ssh.exists()


def test_connect_refuses_a_bad_name_before_it_spends_the_code(owner, ssh):
    assert owner("connect", "ssh://u@h", "--name", "../evil").returncode == 2
    assert not ssh.exists()


def test_connect_local_needs_no_ssh(remote):
    joined = remote("connect", "local", "--json")
    assert joined.returncode == 0, joined.stderr
    assert named(joined) == "local"
    assert remote("ls", "--host", "local", HOSTBOX_URL=CLOSED).returncode == 0
    assert stat.S_IMODE(
        (remote.home / ".hostbox/hosts/local.toml").stat().st_mode
    ) == 0o600  # fmt: skip


def test_exec_goes_through_the_tunnel(owner):
    assert owner("connect", "ssh://u@h", "--name", "a").returncode == 0
    assert owner("create", "--name", "t", "--host", "a").returncode == 0
    said = owner("exec", "t", "--host", "a", "--", "echo", "hi")
    assert (said.returncode, said.stdout) == (0, "hi\n"), said.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_token_here_that_is_closed_stops_only_what_needs_it(owner, tmp_path):
    closed = {"HOSTBOX_CONFIG_DIR": str(tmp_path)}
    (tmp_path / "token").write_text(TOKEN)
    (tmp_path / "token").chmod(0)
    joined = owner("connect", "ssh://u@h", "--name", "a", **closed)
    assert joined.returncode == 0, joined.stderr
    assert owner("ls", "--host", "a", **closed).returncode == 0
    local = owner("connect", "local", **closed)
    assert local.returncode == 2
    assert "cannot verify" in local.stderr


def test_connect_local_says_which_shell_is_the_owner_and_which_an_agent(home, capsys):
    from hostbox.cli.connect import saved_as

    args = build().parse_args(["connect", "local"])
    answer = {"installId": "fixture", "token": TOKEN}
    saved_as(args, answer, CLOSED, "fixture")
    said = capsys.readouterr().out
    assert "a shell that can read the owner token" in said
    assert "except for hostbox mcp" in said and "saved agent" in said


def test_connect_local_without_daemon_state_refuses(tmp_path, remote):
    stranger = Rig(tmp_path)
    stranger.url = remote.url
    joined = stranger("connect", "local")
    assert joined.returncode == 2
    assert "cannot verify" in joined.stderr
    assert not (tmp_path / ".hostbox/hosts").exists()


def test_mcp_takes_a_host(owner, remote):
    assert owner("connect", "ssh://u@h", "--name", "a").returncode == 0
    sent = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "list_machines", "arguments": {}}},
    ]  # fmt: skip
    lines = "".join(json.dumps(line) + "\n" for line in sent)
    answered = subprocess.run(
        [sys.executable, "-m", "hostbox", "mcp", "--host", "a"], env=owner.env(),
        input=lines, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    result = json.loads(answered.stdout)["result"]
    assert result["isError"] is False, result


@pytest.mark.parametrize("signal_number", [signal.SIGTERM, signal.SIGHUP])
def test_ending_hostbox_ends_ssh(owner, ssh, signal_number):
    assert owner("connect", "ssh://u@h", "--name", "a").returncode == 0
    mcp = subprocess.Popen(
        [sys.executable, "-m", "hostbox", "mcp", "--host", "a"], env=owner.env(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_machines", "arguments": {}}}  # fmt: skip
    mcp.stdin.write(json.dumps(call) + "\n")
    mcp.stdin.flush()
    mcp.stdout.readline()
    mcp.send_signal(signal_number)
    mcp.wait(10)
    assert gone(ran(ssh)[-1]["pid"])


def test_down_is_not_for_a_saved_host(owner):
    assert owner("connect", "ssh://u@h", "--name", "a").returncode == 0
    assert owner("down", "--host", "a").returncode == 2


def fake_answer(install):
    return {"token": TOKEN, "installId": install, "hostname": "dev box/../x"}


def test_a_hostile_hostname_stays_in_the_folder_and_another_host_is_kept(home):
    first = default_name("dev box/../x", "aaaaaaaa11", None)
    assert first == "dev-box-..-x"
    save(first, "https://one.example", "hbo_1", "aaaaaaaa11")
    assert default_name("dev box/../x", "aaaaaaaa11", None) == first
    second = default_name("dev box/../x", "bbbbbbbb22", None)
    assert second == f"{first}-bbbbbbbb"
    assert default_name("////", "cccccccc33", None) == "host"
    assert default_name("devbox", "dddddddd44", "mine") == "mine"


class Paired(httpx.BaseTransport):
    def __init__(self, **answer):
        self.requests, self.answer = [], answer or {"json": fake_answer("i-1")}

    def handle_request(self, request):
        self.requests.append(request)
        return httpx.Response(200, **self.answer)


def test_https_sends_the_code_in_the_body_and_saves_the_address(home, monkeypatch):
    seen = Paired()
    monkeypatch.setattr(
        "hostbox.cli.connect.client_at",
        lambda url: nullcontext(Client(url, None, transport=seen)),
    )
    assert main(["connect", "https://devbox.example", "--pair", "7K3M-Q9XA"]) == 0
    (request,) = seen.requests
    assert str(request.url) == "https://devbox.example/v1/pair"
    assert json.loads(request.content) == {"code": "7K3M-Q9XA"}
    assert load("dev-box-..-x")["address"] == "https://devbox.example"


def test_https_with_no_code_reads_it_from_stdin_not_the_command_line(home, monkeypatch):
    seen = Paired()
    monkeypatch.setattr(
        "hostbox.cli.connect.client_at",
        lambda url: nullcontext(Client(url, None, transport=seen)),
    )
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"7K3M-Q9XA\n")))
    assert main(["connect", "https://devbox.example"]) == 0
    assert json.loads(seen.requests[0].content) == {"code": "7K3M-Q9XA"}


@pytest.mark.parametrize(
    "answer",
    [
        {"json": fake_answer("i-1") | {"token": "hbo_\U0001f600"}},
        {"json": fake_answer("i-1") | {"token": None}},
        {"json": fake_answer(None)},
        {"json": fake_answer("\U0001f600")},
        {"json": fake_answer("i-1") | {"hostname": 7}},
        {"json": {"installId": "i-1"}},
        {"json": []},
        {"content": b"<html>not hostbox</html>"},
    ],
)
def test_an_answer_that_is_not_hostboxs_saves_nothing(
    home, monkeypatch, capsys, answer
):
    seen = Paired(**answer)
    monkeypatch.setattr(
        "hostbox.cli.connect.client_at",
        lambda url: nullcontext(Client(url, None, transport=seen)),
    )
    assert main(["connect", "https://devbox.example", "--pair", "7K3M-Q9XA"]) == 1
    assert "not a hostbox host" in capsys.readouterr().err
    assert not (home / ".hostbox/hosts").exists()


def test_a_hostname_with_a_leading_underscore_still_saves(home):
    save(default_name("_gateway", "i-1", None), "https://x.example", TOKEN, "i-1")
    assert load("gateway")["install_id"] == "i-1"


def test_https_with_no_code_at_all_says_where_to_get_one(home, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO()))
    assert main(["connect", "https://devbox.example"]) == 2
    assert "sudo hostbox pair" in capsys.readouterr().err


def pairs_as(monkeypatch, hostname, install):
    answer = {"token": TOKEN, "installId": install, "hostname": hostname}
    monkeypatch.setattr(
        "hostbox.cli.connect.client_at",
        lambda url: nullcontext(Client(url, None, transport=Paired(json=answer))),
    )


def connect_to(address, *more):
    return main(["connect", address, "--pair", "7K3M-Q9XA", *more])


def test_a_suffixed_name_held_by_another_install_is_kept(home, monkeypatch):
    save("devbox", "https://one.example", "hbo_1", "11111111")
    save("devbox-22222222", "https://three.example", "hbo_3", "33333333")
    name = default_name("devbox", "22222222", None)
    assert name not in ("devbox", "devbox-22222222")
    pairs_as(monkeypatch, "devbox", "22222222")
    assert connect_to("https://two.example") == 0
    assert load("devbox")["token"] == "hbo_1"
    assert load("devbox-22222222")["token"] == "hbo_3"
    assert load(name)["address"] == "https://two.example"
    assert default_name("devbox", "22222222", None) == name


def test_every_candidate_held_moves_on_to_the_next(home):
    save("devbox", "https://a.example", "hbo_a", "aaaaaaaa")
    save("devbox-22222222", "https://b.example", "hbo_b", "bbbbbbbb")
    save("devbox-22222222-2", "https://c.example", "hbo_c", "cccccccc")
    assert default_name("devbox", "22222222", None) == "devbox-22222222-3"


def test_a_name_the_caller_gave_replaces_another_install(home, monkeypatch):
    save("devbox", "https://one.example", "hbo_1", "11111111")
    pairs_as(monkeypatch, "devbox", "22222222")
    assert connect_to("https://two.example", "--name", "devbox") == 0
    assert load("devbox")["install_id"] == "22222222"


def test_connect_local_keeps_another_install_saved_as_local(remote):
    hosts = remote.home / ".hostbox/hosts"
    hosts.mkdir(parents=True, exist_ok=True)
    held = 'address = "https://x.example"\ntoken = "hbo_x"\ninstall_id = "other"\n'
    (hosts / "local.toml").write_text(held)
    joined = remote("connect", "local", "--json")
    assert joined.returncode == 0, joined.stderr
    assert named(joined).startswith("local-")
    assert (hosts / "local.toml").read_text() == held


@pytest.mark.parametrize("held", ['address = "https://x"\n', "not toml ["])
def test_an_entry_with_no_readable_install_is_kept(home, monkeypatch, held):
    entry = home / ".hostbox/hosts/devbox.toml"
    entry.parent.mkdir(parents=True)
    entry.write_text(held)
    pairs_as(monkeypatch, "devbox", "22222222")
    assert connect_to("https://two.example") == 0
    assert entry.read_text() == held
    assert load("devbox-22222222")["address"] == "https://two.example"


def test_an_install_id_with_odd_characters_still_makes_a_name(home, monkeypatch):
    save("devbox", "https://one.example", "hbo_1", "11111111")
    pairs_as(monkeypatch, "devbox", "a/b:c.d/e")
    assert connect_to("https://two.example") == 0
    assert load("devbox-a-b-c.d-")["install_id"] == "a/b:c.d/e"


def test_two_connects_at_once_keep_both_hosts(home, monkeypatch):
    answers = {
        f"https://{install}.example": {
            "token": TOKEN, "installId": install, "hostname": "ubuntu",
        }
        for install in ("aaaaaaaa", "bbbbbbbb")
    }  # fmt: skip
    monkeypatch.setattr(
        "hostbox.cli.connect.client_at",
        lambda url: nullcontext(Client(url, None, transport=Paired(json=answers[url]))),
    )
    both_chose = Barrier(2)
    choose = default_name

    def chosen_together(*given):
        name = choose(*given)
        with suppress(BrokenBarrierError):
            if both_chose.wait(timeout=0.5):
                sleep(0.1)
        return name

    monkeypatch.setattr("hostbox.cli.connect.default_name", chosen_together)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(connect_to, answers)) == [0, 0]
    saved = home.joinpath(".hostbox/hosts").glob("*.toml")
    assert sorted(load(entry.stem)["install_id"] for entry in saved) == [
        "aaaaaaaa", "bbbbbbbb",
    ]  # fmt: skip


VALUE = re.compile(r"hba_[A-Za-z0-9_-]{43}")


def at_mcp(remote, value):
    sent = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    bearer = {"Authorization": f"Bearer {value}"}
    return httpx.post(f"{remote.url}/mcp", headers=bearer, json=sent).status_code


def test_token_create_ls_and_revoke_run_on_the_host_over_ssh(owner, remote, ssh):
    assert owner("connect", "ssh://user@host", "--name", "devbox").returncode == 0
    made = owner("token", "create", "laptop", "--host", "devbox")
    assert made.returncode == 0, made.stderr
    (value,) = VALUE.findall(made.stdout + made.stderr)
    said = "Token laptop, scope own, 4 machines at most, expires "
    assert made.stdout.startswith(said)
    assert json.loads(made.stdout[made.stdout.index("{") :]) == {
        "command": "hostbox", "args": ["mcp", "--host", "devbox"],
        "env": {"HOSTBOX_TOKEN": value},
    }  # fmt: skip
    assert at_mcp(remote, value) == 200
    asked = ran(ssh)[-1]["argv"]
    head = ["sudo", "-n", "hostbox", "token", "create", "--host=.", "--json"]
    assert asked[8:15] == head
    assert asked[-2:] == ["--", "laptop"]
    assert value not in ssh.read_text()
    flags = ("--all", "--expires", "30d", "--host", "devbox", "--json")
    wide = json.loads(owner("token", "create", "wide", *flags).stdout)
    assert (wide["scope"], bool(VALUE.fullmatch(wide["token"]))) == ("all", True)
    listed = owner("token", "ls", "--host", "devbox")
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout.splitlines()[0].split()[:2] == ["NAME", "SCOPE"]
    assert "laptop" in listed.stdout and "hba_" not in listed.stdout
    ended = owner("token", "revoke", "laptop", "--host", "devbox")
    assert (ended.returncode, ended.stdout) == (0, "laptop revoked\n"), ended.stderr
    assert at_mcp(remote, value) == 401
    rows = json.loads(owner("token", "ls", "--host", "devbox", "--json").stdout)
    assert [x["name"] for x in rows["tokens"] if x["revokedAt"]] == ["laptop"]


def test_a_hostile_token_name_reaches_the_host_as_one_word(owner, ssh, tmp_path):
    assert owner("connect", "ssh://user@host", "--name", "devbox").returncode == 0
    name = f"it's a; touch {tmp_path}/pwned"
    made = owner("token", "create", "--host", "devbox", "--", name)
    assert not (tmp_path / "pwned").exists()
    asked = ran(ssh)[-1]["argv"]
    assert shlex.split(" ".join(asked[1:]))[-1] == name
    assert (made.returncode, "bad_request" in made.stderr) == (2, True), made.stderr


def test_a_tailnet_host_says_to_make_the_token_on_the_host(owner, ssh, monkeypatch):
    monkeypatch.setenv("HOME", str(owner.home))
    save("tail", "https://box.tail1234.ts.net", TOKEN, "i")
    for verb in (["create", "laptop"], ["ls"], ["revoke", "laptop"]):
        refused = owner("token", *verb, "--host", "tail")
        assert refused.returncode == 2
        assert f"sudo hostbox token {' '.join(verb)}" in refused.stderr
        assert len(refused.stderr.strip().splitlines()) == 1
    assert not ssh.exists()


def test_a_failed_token_command_on_the_host_says_why(owner, ssh, monkeypatch):
    assert owner("connect", "ssh://user@host", "--name", "devbox").returncode == 0
    monkeypatch.setenv("FAKE_SSH_REFUSES", "sudo: a terminal is required")
    refused = owner("token", "create", "laptop", "--host", "devbox")
    assert refused.returncode != 0
    assert "sudo: a terminal is required" in refused.stderr
    assert "sudo hostbox token create laptop" in refused.stderr


@pytest.fixture
def bare(owner):
    """Nothing in the environment names a server, so a saved host decides."""
    owner.env = lambda **extra: {
        k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")
    } | {"HOME": str(owner.home)} | extra  # fmt: skip
    return owner


def test_a_first_run_over_ssh_needs_no_host_flag(bare, remote, ssh):
    first = bare("ls", HOSTBOX_URL=CLOSED).stderr.splitlines()[0]
    assert first.endswith("or run hostbox connect to save a host (host_unavailable)")
    assert bare("connect", "ssh://user@host").returncode == 0
    for argv in FIRST_RUN:
        done = bare(*argv)
        assert done.returncode == 0, (argv, done.stderr)


def test_the_last_host_connected_is_the_default_and_another_can_be_picked(bare, ssh):
    for name in ("a", "b"):
        assert bare("connect", "ssh://user@host", "--name", name).returncode == 0
    listed = json.loads(bare("hosts", "ls", "--json").stdout)["hosts"]
    assert [(x["name"], x["default"]) for x in listed] == [("a", False), ("b", True)]

    def entry():
        said = bare("token", "create", f"t{len(ran(ssh))}").stdout
        return json.loads(said[said.index("{") :])["args"]

    assert entry() == ["mcp", "--host", "b"]
    assert bare("hosts", "use", "a").returncode == 0
    assert re.search(r"^\*\s+a\s", bare("hosts", "ls").stdout, re.MULTILINE)
    assert entry() == ["mcp", "--host", "a"]
    assert bare("hosts", "use", "nowhere").returncode == 4


def paired_in_lima(remote, install):
    """local as a Mac's install saved it with no owner credential."""
    code = remote("pair").stdout.strip()
    token = paired(Client(remote.url, None), code, None)["token"]
    save("local", remote.url, token, install, lima="hostbox")


def test_the_macs_local_makes_tokens_in_its_virtual_machine(
    bare, remote, ssh, monkeypatch, tmp_path
):
    fake = Path(__file__).with_name("fake_limactl.py")
    (ssh.parent / "limactl").write_text(
        f'#!/bin/sh\nexec {shlex.join([sys.executable, str(fake)])} "$@"\n'
    )
    (ssh.parent / "limactl").chmod(0o755)
    monkeypatch.setenv("HOME", str(bare.home))
    owner_token = (remote.home / ".hostbox/token").read_text()
    install = Client(remote.url, owner_token).host()["installId"]
    paired_in_lima(remote, install)
    made = bare("token", "create", "laptop")
    (value,) = set(VALUE.findall(made.stdout))
    assert f"address  {remote.url}/mcp" in made.stdout and at_mcp(remote, value) == 200
    assert "laptop" in bare("token", "ls").stdout
    assert bare("token", "revoke", "laptop").returncode == 0
    assert at_mcp(remote, value) == 401
    name = f"it's a; touch {tmp_path}/pwned"
    hostile = bare("token", "create", "--", name)
    assert (hostile.returncode, "bad_request" in hostile.stderr) == (2, True)
    assert not (tmp_path / "pwned").exists()
    asked = [json.loads(x) for x in (ssh.parent / "lima.log").read_text().splitlines()]
    assert asked[0][:6] == ["shell", "--workdir", "/", "hostbox", "sudo", "hostbox"]
    assert asked[0][-2:] == ["--", "laptop"] and asked[-1][-1] == name
    seen, browser = browser_at(tmp_path)
    opened = bare("open", BROWSER=browser)
    assert (opened.returncode, opened.stderr) == (0, "")
    argv, _ = json.loads(seen.read_text())
    assert re.fullmatch(rf"{remote.url}/#[0-9A-Z-]+", followed(argv[1]))


def on_the_host(rig, *argv, **extra):
    env = {"PATH": os.environ["PATH"], "HOME": str(rig.home)} | extra
    return subprocess.run(
        [sys.executable, "-m", "hostbox", *argv], env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def test_on_the_host_the_token_commands_take_the_owner_token(remote, tmp_path):
    assert remote("connect", "local").returncode == 0
    for n, given in enumerate(({"HOSTBOX_HOST": "local"}, {})):
        for argv in FIRST_RUN[1:]:
            named = [f"{word}{n}" if word == "laptop" else word for word in argv]
            done = on_the_host(remote, *named, **given)
            assert done.returncode == 0, (argv, given, done.stderr)
    if os.geteuid():  # root reads any file, so it gets none here
        (tmp_path / "token").write_text("hbo_unread")
        (tmp_path / "token").chmod(0)
    closed = {"HOSTBOX_HOST": "local", "HOSTBOX_CONFIG_DIR": str(tmp_path)}
    refused = on_the_host(remote, "token", "create", "laptop", **closed)
    assert refused.returncode == 3
    assert "sudo" not in refused.stderr and "owner" in refused.stderr
    for argv in (("pair",), ("secrets", "ls"), ("admin", "reap", "--host", "local")):
        refused = on_the_host(remote, *argv, **closed)
        assert refused.returncode == 3
        assert "sudo" not in refused.stderr and "owner" in refused.stderr
    opened = on_the_host(remote, "open", BROWSER="true", **closed)
    assert "not signed in" in opened.stderr and "sudo hostbox pair" in opened.stderr


# Each command whose route an agent token of scope own may not call.
OWNER_ONLY = (
    ("pair",), ("open",), *FIRST_RUN[1:],
    ("secrets", "set", "key", "--host", "api.example.com"), ("secrets", "ls"),
    ("secrets", "rm", "key", "--yes"), ("admin", "gc"), ("admin", "reap"),
    ("admin", "drain", "--resume"), ("port", "nosuch", "80"),
)  # fmt: skip


@pytest.mark.parametrize("chosen", ["nothing saved", "the default", "HOSTBOX_HOST"])
def test_on_the_host_an_owner_command_is_the_same_after_connect_local(
    remote, tmp_path, chosen
):
    seen, browser = browser_at(tmp_path)
    given = {"BROWSER": browser, "HOSTBOX_URL": remote.url}
    if chosen != "nothing saved":
        assert remote("connect", "local").returncode == 0
        given = {"BROWSER": browser}
    if chosen == "HOSTBOX_HOST":
        given["HOSTBOX_HOST"] = "local"
    codes = []
    for argv in OWNER_ONLY:
        done = subprocess.run(
            [sys.executable, "-m", "hostbox", *argv], input="v\n", text=True,
            capture_output=True, timeout=60,
            env={"PATH": os.environ["PATH"], "HOME": str(remote.home)} | given,
        )  # fmt: skip
        codes.append((argv, done.returncode, done.stderr))
    assert [(a, c) for a, c, _ in codes] == [(a, 4 if a[0] == "port" else 0)
                                             for a in OWNER_ONLY], codes  # fmt: skip
    argv, _ = json.loads(seen.read_text())
    assert "#" in followed(argv[1]) and "not signed in" not in codes[1][2]


@pytest.mark.parametrize("channel", ["lima", "ssh"])
def test_the_owner_token_here_never_goes_through_a_tunnel(
    bare, remote, ssh, monkeypatch, channel
):
    if channel == "lima":
        monkeypatch.setenv("HOME", str(bare.home))
        install = Client(remote.url, owner_token(remote)).host()["installId"]
        paired_in_lima(remote, install)
    else:
        assert bare("connect", "ssh://user@host").returncode == 0
    stray = bare.home / ".hostbox/token"
    stray.write_text(owner_token(remote))
    stray.chmod(0o600)
    for argv in (("pair",), ("admin", "gc"), ("admin", "reap")):
        refused = bare(*argv)
        assert (refused.returncode, "may not call" in refused.stderr) == (3, True)
        assert "sudo" not in refused.stderr


def owner_token(rig):
    return (rig.home / ".hostbox/token").read_text()


def test_hostbox_mcp_keeps_the_saved_agent_token_here(home, monkeypatch):
    save("local", "http://127.0.0.1:9", TOKEN, "i", scope="host")
    (home / "token").write_text("hbo_" + "o" * 43)
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(home))
    monkeypatch.setattr("hostbox.client.client.holder", lambda _: 42)
    where = Dirs(home, home, home / ".hostbox")
    (where.run / "hostboxd.pid").write_text("42")
    (where.run / "hostboxd.identity").write_text(where.binding(42, CLOSED))
    (where.run / "hostboxd.url").write_text(CLOSED)
    for agent, token in ((False, "hbo_" + "o" * 43), (True, TOKEN)):
        with reach("local", agent=agent) as client:
            assert client.token == token
    parsed = build().parse_args
    assert parsed(["mcp"]).agent and not hasattr(parsed(["ls"]), "agent")


@pytest.mark.parametrize("more", [{}, {"machine": "m1"}, {"scope": "machine"}])
def test_a_host_not_saved_for_the_whole_host_keeps_its_own_token(
    home, monkeypatch, more
):
    # A file an earlier `connect --machine` wrote has no `machine` and no `scope`.
    save("pinned", "http://127.0.0.1:9", TOKEN, "i", **more)
    (home / "token").write_text("hbo_" + "o" * 43)
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(home))
    with reach("pinned") as client:
        assert client.token == TOKEN


def test_a_reader_never_sees_the_default_half_written(home, monkeypatch):
    from hostbox.client import hosts

    save("one", "http://127.0.0.1:9", TOKEN, "i")
    save("two", "http://127.0.0.1:9", TOKEN, "i")
    hosts.mark("one")
    seen, written = [], Path.write_text

    def watched(path, text, *more):
        seen.append(hosts.chosen(None))
        done = written(path, text, *more)
        seen.append(hosts.chosen(None))
        return done

    monkeypatch.setattr(Path, "write_text", watched)
    hosts.mark("two")
    assert seen == ["one", "one"] and hosts.chosen(None) == "two"
    kept = (home / ".hostbox/hosts").iterdir()
    assert [x.name for x in kept if "default" in x.name] == [".default"]


def test_a_command_reads_the_default_host_once(home, monkeypatch, capsys):
    from hostbox.client import hosts

    for name in ("a", "b"):
        save(name, f"https://{name}.example", TOKEN, "i")
    hosts.mark("a")

    def switched(name, *more):
        hosts.mark("b")  # another shell runs `hostbox hosts use b` meanwhile
        return nullcontext(Client(f"https://{name}.example", TOKEN))

    monkeypatch.setattr("hostbox.client.hosts.reach", switched)
    assert main(["token", "create", "laptop"]) == 2
    said = capsys.readouterr().err
    assert "a holds no owner token" in said and "b holds" not in said


def test_a_host_saved_without_a_scope_says_to_connect_again(remote):
    assert remote("connect", "local").returncode == 0
    file = remote.home / ".hostbox/hosts/local.toml"
    kept = [x for x in file.read_text().splitlines(True) if "scope" not in x]
    file.write_text("".join(kept))
    refused = on_the_host(remote, "secrets", "ls")
    assert (refused.returncode, len(refused.stderr.splitlines())) == (3, 1)
    assert "run hostbox connect local again" in refused.stderr
    assert remote("connect", "local").returncode == 0
    assert on_the_host(remote, "secrets", "ls").returncode == 0


def test_a_command_sent_to_a_host_stays_on_that_host(home, monkeypatch):
    from hostbox.client import hosts

    save("other", "https://other.example", TOKEN, "i")
    monkeypatch.setenv("HOSTBOX_HOST", "other")
    assert hosts.chosen(None) == "other" and hosts.chosen(".") is None
    assert build().parse_args(["token", "ls", "--host=.", "--json"]).host == "."
    assert build().parse_args(["pair", "--host=."]).host == "."


SECRET = "sk-never-in-argv-" + "7" * 32


def put_secret(rig, *argv, **extra):
    return subprocess.run(
        [sys.executable, "-m", "hostbox", "secrets", "set", *argv], input=SECRET,
        env=rig.env(**extra), capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def test_secrets_run_on_the_host_over_ssh_and_the_value_rides_stdin(
    owner, remote, ssh
):
    from test_secret_commands import stored, typed

    assert owner("connect", "ssh://user@host", "--name", "devbox").returncode == 0
    made = put_secret(owner, "KEY", "--host", "api.example.com", HOSTBOX_HOST="devbox")
    assert (made.returncode, made.stdout) == (0, "KEY stored, version 1\n"), made
    asked = ran(ssh)[-1]
    assert asked["argv"][8:] == [
        "sudo", "-n", "hostbox", "secrets", "set", "--on=.", "--json",
        "--host", "api.example.com", "--", "KEY",
    ] and not asked["quiet"]  # fmt: skip
    assert stored(remote, "KEY").value == SECRET
    tty = type("Tty", (), {"env": lambda _: owner.env(HOSTBOX_HOST="devbox")})()
    argv = ["secrets", "set", "KEY", "--host", "api.example.com"]
    code, screen = typed(tty, argv, SECRET + "2", b"shown")
    assert (code, "KEY stored, version 2" in screen) == (0, True), screen
    assert stored(remote, "KEY").value == SECRET + "2"
    listed = owner("secrets", "ls", HOSTBOX_HOST="devbox")
    assert listed.stdout.split()[3:] == ["KEY", "api.example.com", "2"], listed
    gone = owner("secrets", "rm", "KEY", "--yes", HOSTBOX_HOST="devbox")
    assert (gone.returncode, gone.stdout) == (0, "KEY deleted\n"), gone.stderr
    assert ran(ssh)[-1]["argv"][-4:] == ["--json", "--yes", "--", "KEY"]
    assert stored(remote, "KEY") is None
    assert SECRET not in ssh.read_text() and "hba_" not in ssh.read_text()
    for said in (made, listed, gone):
        assert SECRET not in said.stdout + said.stderr


def test_the_macs_local_stores_a_secret_in_its_virtual_machine(
    bare, remote, ssh, monkeypatch
):
    from test_secret_commands import stored

    fake = Path(__file__).with_name("fake_limactl.py")
    (ssh.parent / "limactl").write_text(
        f'#!/bin/sh\nexec {shlex.join([sys.executable, str(fake)])} "$@"\n'
    )
    (ssh.parent / "limactl").chmod(0o755)
    monkeypatch.setenv("HOME", str(bare.home))
    install = Client(remote.url, owner_token(remote)).host()["installId"]
    paired_in_lima(remote, install)
    assert put_secret(bare, "KEY", "--host", "api.example.com").returncode == 0
    assert stored(remote, "KEY").value == SECRET
    assert "KEY" in bare("secrets", "ls").stdout
    assert bare("secrets", "rm", "KEY", "--yes").returncode == 0
    lima = (ssh.parent / "lima.log").read_text()
    assert "secrets" in lima and SECRET not in lima


def test_an_own_token_is_told_who_may_widen_egress_and_learns_nothing(
    owner, remote, ssh
):
    at, allow = {"HOSTBOX_HOST": "devbox"}, ("--allow", "api.example.com")
    assert owner("connect", "ssh://user@host", "--name", "devbox").returncode == 0
    stored = put_secret(owner, "KEY", "--host", allow[1], **at)
    assert stored.returncode == 0, stored.stderr
    said = []
    for wanted in (("--secret", "KEY"), ("--secret", "NOPE"), ("--allow", "x.org")):
        refused = owner("create", *allow, *wanted, **at)
        assert refused.returncode == 3 and len(refused.stderr.splitlines()) == 1
        assert "hostbox connect ssh://user@host --name devbox --owner" in refused.stderr
        assert SECRET not in refused.stderr
        said.append(refused.stderr.rsplit(" (", 1)[0])
    assert said[0] == said[1]
    flags = ("--all", "--expires", "1d", "--host", "devbox", "--json")
    wide = json.loads(owner("token", "create", "wide", *flags).stdout)["token"]
    made = owner("create", *allow, "--secret", "KEY", HOSTBOX_TOKEN=wide, **at)
    assert made.returncode == 0, made.stderr


def test_a_token_in_the_environment_never_goes_to_a_daemon_nobody_named(
    home, monkeypatch, capsys
):
    sent = []
    monkeypatch.setattr(Client, "request", lambda self, *a, **k: sent.append(self))
    for each in ("HOSTBOX_URL", "HOSTBOX_HOST"):
        monkeypatch.delenv(each, raising=False)
    monkeypatch.setenv("HOSTBOX_TOKEN", TOKEN)
    save("devbox", "ssh://user@host", "hba_" + "s" * 43, "i")
    for argv in (["ls"], ["mcp"], ["secrets", "ls"]):
        assert main(argv) == 2 and sent == []
        (line,) = capsys.readouterr().err.splitlines()
        assert "HOSTBOX_HOST=devbox" in line and "HOSTBOX_TOKEN" in line
    save("local", "http://127.0.0.1:8817", "hba_" + "s" * 43, "i", scope="host")
    (home / ".hostbox/hosts/.default").write_text("local\n")
    with reach(chosen(None)) as client:
        assert (client.url, client.token) == ("http://127.0.0.1:8817", TOKEN)


# Leaves a timestamp for the parent it ran under, as sudo does with no terminal.
PASSWORD_SUDO = """#!/bin/sh
if [ "$1" = -S ]; then
    IFS= read -r p; echo "$p" >> "$HOME/.sudo-read"; [ "$p" = right ] || exit 1
    exec touch "$HOME/.sudo-$PPID"
fi
[ -e "$HOME/.sudo-$PPID" ] || { echo "sudo: a password is required" >&2; exit 1; }
shift; exec "$@"
"""


def test_password_sudo_reads_the_password_first_and_never_the_value(
    remote, ssh, monkeypatch
):
    from test_secret_commands import stored

    from hostbox.client import tunnel

    (Path(os.environ["FAKE_SSH_BIN"]) / "sudo").write_text(PASSWORD_SUDO)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setenv("FAKE_SSH_QUIET", "1")
    words = ("sudo", "hostbox", "secrets", "set", "--on=.", "--json",
             "--host", "api.example.com", "--", "KEY")  # fmt: skip
    for password in ("wrong", "right"):
        monkeypatch.setattr(tunnel, "getpass", lambda _, typed=password: typed)
        status, _, said = tunnel.on_host(Ssh("user@host"), *words, given=SECRET)
        assert status == (password == "wrong"), said
        assert stored(remote, "KEY") is None or password == "right"
    assert stored(remote, "KEY").value == SECRET
    assert (remote.home / ".sudo-read").read_text().split() == ["wrong", "right"]
    assert SECRET not in ssh.read_text()
