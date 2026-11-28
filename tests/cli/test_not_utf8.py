import os
import subprocess
import sys

import pytest
from cli_rig import Rig

from hostbox.cli import template

BYTES = b"\x7fELF\xb7\xff\x00 a binary\n"
# Strict is a UTF-8 locale's stdin, and surrogateescape is the C locale's.
READERS = ("utf-8:strict", "utf-8:surrogateescape")


def fed(tmp_path, data: bytes, *argv, reader=READERS[0]):
    """Nothing listens at the rig's address, so any request is host_unavailable."""
    env = Rig(tmp_path).env(PYTHONIOENCODING=reader)
    return subprocess.run(
        [sys.executable, "-m", "hostbox", *argv], env=env, input=data,
        capture_output=True, timeout=60,
    )  # fmt: skip


def refused(said, *words):
    lines = said.stderr.decode().splitlines()
    assert (said.returncode, len(lines)) == (2, 1), said.stderr.decode()
    assert all(word in lines[0] for word in ("UTF-8 text", "bad_request", *words))


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("data", [BYTES, b"\xff" * (3 * 2**20)])
def test_exec_refuses_stdin_that_is_not_utf8_before_any_request(tmp_path, reader, data):
    said = fed(tmp_path, data, "exec", "t", "--stdin", "--", "cat", reader=reader)
    refused(said, "stdin must be", "hostbox push MACHINE FILE")


@pytest.mark.parametrize("reader", READERS)
def test_secrets_set_refuses_a_value_that_is_not_utf8(tmp_path, reader):
    argv = ("secrets", "set", "K", "--host", "example.com")
    refused(fed(tmp_path, BYTES, *argv, reader=reader), "secret's value")


@pytest.mark.parametrize("reader", READERS)
def test_connect_refuses_a_pairing_code_that_is_not_utf8(tmp_path, reader):
    said = fed(tmp_path, b"\xff\xfe\n", "connect", "https://127.0.0.1:9", reader=reader)
    refused(said, "pairing code")


@pytest.mark.parametrize("words", [
    ("exec", "t", "--", "echo", os.fsdecode(b"\xff")),
    ("exec", "t", "--env", os.fsdecode(b"K=\xff"), "--", "env"),
    ("exec", "t", "--cwd", os.fsdecode(b"/data/\xff"), "--", "ls"),
    ("exec", os.fsdecode(b"\xff"), "--", "true"),
    ("pull", "t", os.fsdecode(b"/data/\xff"), "here"),
])  # fmt: skip
def test_an_argument_that_is_not_utf8_is_refused_before_any_request(tmp_path, words):
    refused(fed(tmp_path, b"", *words), "argument or value")


def test_a_dockerfile_that_is_not_utf8_still_has_its_bases_read(tmp_path, monkeypatch):
    monkeypatch.setattr(template, "image_id", lambda ref: f"sha256:{ref}")
    (file := tmp_path / "Dockerfile").write_bytes(b"FROM base AS b\nRUN echo \xff\n")
    assert template.bases(file) == {"sha256:base"}


class Endless:
    """A pipe that never ends: reading it whole would never return."""

    def __init__(self, first: bytes):
        self.first, self.read_bytes = first, 0

    def read(self, most: int = -1) -> bytes:
        assert 0 < most <= 2**16, "read in bounded pieces"
        self.read_bytes += most
        assert self.read_bytes <= 2**21, "stopped at the refusal"
        data, self.first = (self.first + b"a" * most)[:most], b""
        return data

    def readline(self, most: int = -1) -> bytes:
        return self.read(most)


REFUSED = [(b"\xff", "bad_request"), (b"", "too_large")]


@pytest.mark.parametrize("line", [False, True])
@pytest.mark.parametrize(("first", "code"), REFUSED)
def test_piped_input_is_refused_without_reading_it_all(monkeypatch, line, first, code):
    import types

    from hostbox.cli import commands
    from hostbox.client.client import HostboxError

    pipe = Endless(first)
    monkeypatch.setattr(commands.sys, "stdin", types.SimpleNamespace(buffer=pipe))
    with pytest.raises(HostboxError) as refused:
        commands.piped_text("not UTF-8 text", line)
    assert refused.value.code == code
    assert pipe.read_bytes <= (2**16 if first else 2**21)
