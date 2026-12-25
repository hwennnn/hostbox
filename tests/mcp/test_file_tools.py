from base64 import b64decode, b64encode
from contextlib import contextmanager

from hostbox.mcp.tools import read_file


class Bytes:
    def __init__(self, data):
        self.data = data

    @contextmanager
    def file_bytes(self, machine, path):
        yield iter([self.data])


def test_list_files_shows_a_directory_and_a_text_file(agent):
    agent.tool("create_machine", name="t")
    agent.tool("exec", machine="t", cmd="echo hi > /data/home/note")
    listing = agent.tool("list_files", machine="t")["guestOutput"]
    assert [entry["path"] for entry in listing["entries"]] == ["/data/home/note"]
    file = agent.tool("list_files", machine="t", path="/data/home/note")
    assert file["guestOutput"]["content"] == "hi\n"


def test_list_files_refusals_carry_the_code(agent):
    agent.tool("create_machine", name="t")
    missing = agent.refusal("list_files", machine="t", path="/data/nope")
    assert missing["code"] == "not_found"


def test_read_file_answers_text_as_text(agent):
    agent.tool("create_machine", name="t")
    agent.tool("exec", machine="t", cmd="echo héllo > /data/home/note")
    assert agent.tool("read_file", machine="t", path="/data/home/note") == {
        "path": "/data/home/note", "base64": False, "truncated": False,
        "guestOutput": {"content": "héllo\n"},
    }  # fmt: skip


def test_read_file_cuts_at_max_bytes_and_keeps_a_character_whole(agent):
    agent.tool("create_machine", name="t")
    agent.tool("exec", machine="t", cmd="echo héllo > /data/home/note")
    cut = agent.tool("read_file", machine="t", path="/data/home/note", max_bytes=2)
    assert cut["guestOutput"]["content"] == "h"
    assert (cut["base64"], cut["truncated"]) == (False, True)


def test_read_file_answers_other_bytes_as_base64():
    client = Bytes(b"\xff\xfe\x00")
    answer = read_file(client, {"machine": "t", "path": "/data/x"})
    assert answer["base64"] is True
    assert b64decode(answer["guestOutput"]["content"]) == b"\xff\xfe\x00"


def test_read_file_refuses_a_directory_and_a_big_max(agent):
    agent.tool("create_machine", name="t")
    refused = agent.refusal("read_file", machine="t", path="/data/home")
    assert refused["code"] == "not_a_file"
    refused = agent.refusal("read_file", machine="t", path="/x", max_bytes=2**20 + 1)
    assert refused["code"] == "bad_request"


def test_write_file_then_read_it_back(agent):
    agent.tool("create_machine", name="t")
    made = agent.tool("write_file", machine="t", path="/data/home/w", content="héllo")
    assert made == {"path": "/data/home/w", "size": 6}
    read = agent.tool("read_file", machine="t", path="/data/home/w")
    assert read["guestOutput"]["content"] == "héllo"


def test_write_file_takes_base64_parents_and_mode(agent):
    agent.tool("create_machine", name="t")
    content = b64encode(b"\xff").decode()
    agent.tool(
        "write_file", machine="t", path="/data/home/a/b", content=content, base64=True,
        parents=True, mode="0600",
    )  # fmt: skip
    read = agent.tool("read_file", machine="t", path="/data/home/a/b")
    assert read["base64"] is True
    assert b64decode(read["guestOutput"]["content"]) == b"\xff"
    file = agent.tool("list_files", machine="t", path="/data/home/a/b")
    assert file["guestOutput"]["mode"] == "0600"


def test_write_file_refusals_carry_the_code(agent):
    agent.tool("create_machine", name="t")
    path = "/data/home/no/w"
    refused = agent.refusal("write_file", machine="t", path=path, content="x")
    assert refused["code"] == "missing_parent"
    big = "x" * (2**20 + 1)
    refused = agent.refusal("write_file", machine="t", path="/data/home/w", content=big)
    assert refused["code"] == "too_large"
    refused = agent.refusal(
        "write_file", machine="t", path="/data/home/w", content="@@", base64=True
    )
    assert refused["code"] == "bad_request"
