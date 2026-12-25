import json
import os
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

import pytest


def fixture_uid(user, folder):
    from pwd import getpwnam

    account = getpwnam(user)
    if account.pw_name != user or account.pw_dir != folder or account.pw_uid <= 0:
        raise RuntimeError("unexpected SSH fixture account")
    return account.pw_uid


def remove_user(user, folder, uid):
    """A user manager can linger after the last SSH session closes."""
    deadline = monotonic() + 30
    while True:
        if fixture_uid(user, folder) != uid:
            raise RuntimeError("SSH fixture UID changed")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError(f"{user} still busy after SSH closed")
        done = subprocess.run(["userdel", user], timeout=min(10, remaining))
        if done.returncode != 8:
            done.check_returncode()
            return
        sleep(0.5)


def write_rule(rule, text):
    if not os.path.samestat(os.fstat(rule.fileno()), Path(rule.name).lstat()):
        raise RuntimeError("SSH fixture sudoers file replaced")
    rule.seek(0)
    rule.truncate()
    rule.write(text)
    rule.flush()


def revoke_rule(rule):
    with rule:
        # Empty the open file even if someone moved it. Never unlink a replacement.
        rule.truncate(0)
        path = Path(rule.name)
        if not os.path.samestat(os.fstat(rule.fileno()), path.lstat()):
            raise RuntimeError("SSH fixture sudoers file replaced")
        path.unlink()


def clear_state(path, folder, uid):
    if fixture_uid(path.name, folder) != uid:
        raise RuntimeError("SSH fixture UID changed")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"unexpected sudo state at {path}")
    path.unlink()


def close_child(child):
    if isinstance(child, subprocess.Popen):
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)
    elif child.isalive():
        child.close(force=True)


@pytest.mark.install
def test_password_sudo_over_real_ssh():
    pexpect = pytest.importorskip("pexpect")
    assert os.geteuid() == 0, "run on a disposable Linux host as root"
    user, password = "hbs" + secrets.token_hex(4), secrets.token_urlsafe(24)
    token, code = "hba_" + "a" * 43, "ABCD-EFGH"
    children = []
    sudoers = Path("/etc/sudoers.d") / user

    def run(*argv, **kwargs):
        done = subprocess.run(argv, capture_output=True, timeout=20, **kwargs)
        assert done.returncode == 0, done.stderr.decode()
        return done

    class Pair(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body["code"] == code
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({
                "token": token, "hostname": "test", "installId": "sudo-test",
            }).encode())

        def log_message(self, *_):
            pass

    with TemporaryDirectory(prefix="hostbox-sudo-", dir="/var/lib") as folder:
        root = Path(folder)
        root.chmod(0o755)
        api = ThreadingHTTPServer(("127.0.0.1", 0), Pair)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.2)
        port, stopping = listener.getsockname()[1], False
        config = root / "sshd_config"

        def accept():
            while not stopping:
                try:
                    connection, _ = listener.accept()
                except TimeoutError:
                    continue
                with connection:
                    children.append(subprocess.Popen(
                        ["/usr/sbin/sshd", "-i", "-e", "-f", str(config)],
                        stdin=connection, stdout=connection, stderr=subprocess.DEVNULL,
                    ))

        thread = Thread(target=accept, daemon=True)
        serving = Thread(target=api.serve_forever, daemon=True)
        uid = rule = None
        state = []
        try:
            run("useradd", "-M", "-d", folder, "-s", "/bin/sh", user)
            uid = fixture_uid(user, folder)
            run("chpasswd", input=f"{user}:{password}\n".encode())
            for key in ("key", "hostkey"):
                run("ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                    "-f", f"{root}/{key}")
            config.write_text(
                f"HostKey {root}/hostkey\nAuthorizedKeysFile {root}/key.pub\n"
                "UsePAM yes\nPasswordAuthentication no\n"
                "KbdInteractiveAuthentication no\n"
                f"AllowUsers {user} root\nPermitRootLogin yes\n"
            )
            known = root / "known"
            public = (root / "hostkey.pub").read_text()
            known.write_text(f"[127.0.0.1]:{port} " + public)
            client = root / "ssh_config"
            client.write_text(
                f"Host *\n IdentityFile {root}/key\n UserKnownHostsFile {known}\n"
                " IdentitiesOnly yes\n StrictHostKeyChecking yes\n"
            )
            bin = root / "bin"
            bin.mkdir()
            ssh = bin / "ssh"
            ssh.write_text(f'#!/bin/sh\nexec /usr/bin/ssh -F {client} "$@"\n')
            ssh.chmod(0o755)
            hostbox = bin / "hostbox"
            made = json.dumps(dict(token=token, name="laptop", scope="own",
                                   maxMachines=4, machineId=None, expiresAt=None),
                              indent=2)
            hostbox.write_text(
                f"#!/bin/sh\ncase \"$1:$2\" in\npair:*) echo {code};;\n"
                f"token:create) printf '%s\\n' {shlex.quote(made)};;\n"
                "token:ls) printf '{\\n  \"tokens\": []\\n}\\n';;\n"
                "token:revoke) printf '{\\n  \"name\": \"laptop\",\\n"
                "  \"scope\": \"own\"\\n}\\n';;\nesac\n"
            )
            hostbox.chmod(0o755)
            audit = Path(os.environ.get("HOSTBOX_SUDO_LOG", root / "sudo.log"))
            logging = "" if os.getenv("HOSTBOX_SUDO_LOG") else (
                f'logfile="{audit}", loglinelen=0, ')
            paths = [Path(d) / user for d in ("/run/sudo/ts", "/var/lib/sudo/lectured")]
            if any(os.path.lexists(path) for path in paths):
                raise FileExistsError("sudo state already exists for the test user")
            rule = sudoers.open("x+")
            state = paths
            os.fchmod(rule.fileno(), 0o440)
            policy = (f'Defaults:{user} secure_path="{bin}:/usr/bin:/bin", '
                      f'{logging}timestamp_timeout=0\n'
                      f'{user} ALL=(root) PASSWD: {hostbox}\n')
            write_rule(rule, policy)
            run("visudo", "-cf", str(sudoers))
            thread.start()
            serving.start()
            endpoint = f"127.0.0.1:{api.server_port}"
            launch = ("import hostbox.client.tunnel as t, hostbox.client.hosts as h; "
                      f"t.HOSTBOXD={endpoint!r}; h.DEFAULT_URL='http://'+t.HOSTBOXD; "
                      "from hostbox.cli.main import main; raise SystemExit(main())")
            env = {"HOME": folder, "PATH": f"{bin}:/usr/bin:/bin"}

            def cli(args, answers=(), expected=0, tty=True):
                argv = [sys.executable, "-c", launch, *shlex.split(args)]
                if tty:
                    child = pexpect.spawn(argv[0], argv[1:], env=env, encoding="utf-8")
                    children.append(child)
                    output = ""
                    for answer in answers:
                        prompt = "(?:sudo password on host|try again): "
                        child.expect(prompt, timeout=20)
                        output += child.before + child.after
                        if answer is None:
                            child.sendcontrol("c")
                        else:
                            if answer == "slow":
                                sleep(7)
                            reply = (password if answer in ("correct", "slow")
                                     else answer)
                            child.sendline(reply)
                    child.expect(pexpect.EOF, timeout=20)
                    output += child.before
                    child.close()
                    status = child.exitstatus
                else:
                    done = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL,
                                          capture_output=True, text=True, timeout=20)
                    output, status = done.stdout + done.stderr, done.returncode
                assert status == expected, (status, output)
                if not tty and expected == 1:
                    assert len(output.strip().splitlines()) == 1
                assert password not in output and code not in output
                assert "waiting for input" not in output
                print(args, "=>", status, output.replace(token, "<token>").strip())
                return output

            connect = f"connect ssh://{user}@127.0.0.1:{port} --name test"
            refusal = cli(connect, expected=1, tty=False)
            assert "sudo hostbox pair" in refusal and "--pair" in refusal
            cli(connect, ["slow"])
            line = next(x for x in reversed(audit.read_text().splitlines())
                        if f"COMMAND={hostbox} pair --host=." in x)
            assert "command not allowed" not in line
            print("restricted PASSWD audit:", line)
            assert cli("token create laptop", ["correct"]).count(token) == 1
            cli("token ls", ["correct"])
            revoked = cli("token revoke laptop", ["correct"])
            assert "laptop revoked" in revoked and token not in revoked
            cli(connect, ["wrong", "correct"])
            assert "authentication failed" in cli(connect, ["wrong"] * 3, expected=1)
            assert "cancelled" in cli(connect, [None], expected=1)
            saved = hostbox.read_text()
            for verb, error, message, status in (
                ("revoke", "not_found", "no token laptop", 4),
                ("create", "name_taken", "a live token is named laptop", 1),
            ):
                detail = {"code": error, "message": message, "requestId": "req_test",
                          "retryable": False}
                body = json.dumps({"error": detail}, indent=2)
                hostbox.write_text(f"#!/bin/sh\necho private-error >&2\nprintf '%s\\n' "
                                   f"{shlex.quote(body)}\nexit {status}\n")
                failure = cli(f"token {verb} laptop", ["correct"], expected=status)
                assert f"{message} ({error}, req_test)" in failure
                assert "private-error" not in failure
            hostbox.write_text("#!/bin/sh\necho private-error >&2\nexit 42\n")
            failure = cli(connect, ["correct"], expected=1)
            assert "command failed on the host (exit 42)" in failure
            assert "cancelled" not in failure and "private-error" not in failure
            hostbox.write_text(saved)
            for verb in ("create laptop", "ls", "revoke laptop"):
                cli(f"token {verb}", expected=1, tty=False)
            policy = policy.replace("PASSWD:", "NOPASSWD:")
            write_rule(rule, policy)
            if tcsh := shutil.which("tcsh"):
                run("usermod", "-s", tcsh, user)
                print("login shell => tcsh")
            cli(connect, tty=False)
            probe = ("from hostbox.client.tunnel import Ssh, on_host; "
                     f"r=on_host(Ssh('root@127.0.0.1', {port}), 'sudo', "
                     f"{str(hostbox)!r}, 'pair'); "
                     "assert r[0] == 0 and len(r[1].strip()) == 9, r[::2]")
            run(sys.executable, "-c", probe, env=env, stdin=subprocess.DEVNULL)
            print("root login => 0, no terminal or password prompt")
            policy = policy.replace(f": {hostbox}\n", ": ALL\n")
            write_rule(rule, policy)
            hostbox.unlink()
            assert "not installed" in cli(connect, expected=1, tty=False)
            write_rule(rule, policy.replace("NOPASSWD:", "PASSWD:"))
            assert "not installed" in cli(connect, ["correct"], expected=1)
        finally:
            stopping = True
            errors = []

            def attempt(action, *args):
                try:
                    action(*args)
                except Exception as error:
                    errors.append(error)

            if rule is not None:
                attempt(revoke_rule, rule)
            if thread.ident:
                attempt(thread.join, 3)
                if thread.is_alive():
                    errors.append(TimeoutError("SSH listener still running"))
            attempt(listener.close)
            if serving.ident:
                attempt(api.shutdown)
            attempt(api.server_close)
            for child in children:
                attempt(close_child, child)
            for path in state:
                attempt(clear_state, path, folder, uid)
            if uid is not None:
                attempt(remove_user, user, folder, uid)
            if errors:
                if (primary := sys.exception()) is not None:
                    errors.insert(0, primary)
                raise BaseExceptionGroup("SSH fixture cleanup failed", errors)
