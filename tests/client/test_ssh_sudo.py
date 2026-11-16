import json
import os
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep

import pytest


@pytest.mark.install
def test_password_sudo_over_real_ssh():
    pexpect = pytest.importorskip("pexpect")
    assert os.geteuid() == 0, "run on a disposable Linux host as root"
    user, password = "hbs" + secrets.token_hex(4), secrets.token_urlsafe(24)
    token, code = "hba_" + "a" * 43, "ABCD-EFGH"
    children = []
    sudoers = Path("/etc/sudoers.d") / user

    def run(*argv, **kwargs):
        done = subprocess.run(argv, capture_output=True, **kwargs)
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

        thread, created = Thread(target=accept), False
        try:
            run("useradd", "-M", "-d", folder, "-s", "/bin/sh", user)
            created = True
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
                "token:revoke) printf '{\\n  \"name\": \"laptop\"\\n}\\n';;\nesac\n"
            )
            hostbox.chmod(0o755)
            audit = Path(os.environ.get("HOSTBOX_SUDO_LOG", root / "sudo.log"))
            logging = "" if os.getenv("HOSTBOX_SUDO_LOG") else (
                f'logfile="{audit}", loglinelen=0, ')
            sudoers.write_text(f'Defaults:{user} secure_path="{bin}:/usr/bin:/bin", '
                               f'{logging}timestamp_timeout=0\n'
                               f'{user} ALL=(root) PASSWD: {hostbox}\n')
            sudoers.chmod(0o440)
            run("visudo", "-cf", str(sudoers))
            thread.start()
            Thread(target=api.serve_forever, daemon=True).start()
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
            cli("token revoke laptop", ["correct"])
            cli(connect, ["wrong", "correct"])
            assert "authentication failed" in cli(connect, ["wrong"] * 3, expected=1)
            assert "cancelled" in cli(connect, [None], expected=1)
            saved = hostbox.read_text()
            for verb, error in (("revoke", "not_found"), ("create", "name_taken")):
                body = json.dumps({"error": {"code": error, "message": error,
                                           "retryable": False}}, indent=2)
                hostbox.write_text(f"#!/bin/sh\necho private-error >&2\nprintf '%s\\n' "
                                   f"{shlex.quote(body)}\nexit 1\n")
                failure = cli(f"token {verb} laptop", ["correct"], expected=1)
                assert f"({error})" in failure and "private-error" not in failure
            hostbox.write_text("#!/bin/sh\necho private-error >&2\nexit 42\n")
            failure = cli(connect, ["correct"], expected=1)
            assert "command failed on the host (exit 42)" in failure
            assert "cancelled" not in failure and "private-error" not in failure
            hostbox.write_text(saved)
            for verb in ("create laptop", "ls", "revoke laptop"):
                cli(f"token {verb}", expected=1, tty=False)
            sudoers.write_text(sudoers.read_text().replace("PASSWD:", "NOPASSWD:"))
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
            sudoers.write_text(sudoers.read_text().replace(f": {hostbox}\n", ": ALL\n"))
            hostbox.unlink()
            assert "not installed" in cli(connect, expected=1, tty=False)
            sudoers.write_text(sudoers.read_text().replace("NOPASSWD:", "PASSWD:"))
            assert "not installed" in cli(connect, ["correct"], expected=1)
        finally:
            stopping = True
            if thread.ident:
                thread.join()
                api.shutdown()
            listener.close()
            api.server_close()
            for child in children:
                if isinstance(child, subprocess.Popen):
                    if child.poll() is None:
                        child.terminate()
                    child.wait()
                elif child.isalive():
                    child.close(force=True)
            sudoers.unlink(missing_ok=True)
            if created:
                run("userdel", user)
                for directory in ("/run/sudo/ts", "/var/lib/sudo/lectured"):
                    (Path(directory) / user).unlink(missing_ok=True)
                print("removed test user, sudoers, timestamps, keys and sshd config")
