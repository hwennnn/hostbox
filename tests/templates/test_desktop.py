import re
from pathlib import Path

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


def test_the_desktop_is_base_with_its_users_and_files_and_starts_nothing():
    assert DOCKERFILE.startswith(NAMED)
    assert "\nLABEL hostbox.desktop=true hostbox.min_mem_mib=2048\n" in DOCKERFILE
    assert "mv /etc/passwd /etc/group /etc/hostbox/" in DOCKERFILE
    assert "ln -s ../run/passwd /etc/passwd" in DOCKERFILE
    assert DOCKERFILE.endswith("\nCOPY hostbox-desktop /usr/local/bin/\n"
                               "RUN chmod 0755 /usr/local/bin/hostbox-desktop\n"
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
