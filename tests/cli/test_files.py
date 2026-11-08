import json

import pytest


@pytest.fixture
def machine(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    assert hostbox("exec", "t", "--", "echo hi > /data/home/note").returncode == 0
    return hostbox


def test_files_lists_a_directory(machine):
    said = machine("files", "t")
    assert (said.returncode, said.stderr) == (0, "")
    assert said.stdout.split()[0] == "0644"
    assert said.stdout.rstrip().endswith("/data/home/note")


def test_files_prints_a_text_file(machine):
    assert machine("files", "t", "/data/home/note").stdout == "hi\n"


def test_files_says_when_it_will_not_print(machine):
    machine("exec", "t", "--", "fallocate -l 1M /data/home/big")
    said = machine("files", "t", "/data/home/big")
    assert said.stdout.rstrip().endswith("/data/home/big")
    assert "hostbox pull" in said.stderr


def test_files_with_json_is_the_object(machine):
    found = json.loads(machine("files", "t", "--json").stdout)
    assert found["type"] == "dir"


def test_a_missing_path_exits_4(machine):
    assert machine("files", "t", "/data/nope").returncode == 4


def test_pull_writes_the_file_here(machine, tmp_path):
    local = tmp_path / "got"
    said = machine("pull", "t", "/data/home/note", str(local))
    assert (said.returncode, said.stderr) == (0, "")
    assert local.read_text() == "hi\n"


def test_pull_names_the_file_after_the_remote_one(machine, tmp_path):
    assert machine("pull", "t", "/data/home/note", str(tmp_path)).returncode == 0
    assert (tmp_path / "note").read_text() == "hi\n"


def test_a_refused_pull_leaves_nothing(machine, tmp_path):
    local = tmp_path / "got"
    assert machine("pull", "t", "/data/nope", str(local)).returncode == 4
    assert list(tmp_path.glob("*got*")) == []


def test_push_then_pull_is_the_same_bytes(machine, tmp_path):
    local = tmp_path / "sent"
    local.write_bytes(bytes(range(256)) * 1000)
    local.chmod(0o750)
    said = machine("push", "t", str(local), "/data/home/sent")
    assert (said.returncode, said.stderr) == (0, "")
    assert (
        machine("pull", "t", "/data/home/sent", str(tmp_path / "back")).returncode == 0
    )
    assert (tmp_path / "back").read_bytes() == local.read_bytes()
    assert (
        json.loads(machine("files", "t", "/data/home/sent", "--json").stdout)["mode"]
        == "0750"
    )


def test_push_names_the_remote_file_after_the_local_one(machine, tmp_path):
    (tmp_path / "named").write_text("x")
    assert machine("push", "t", str(tmp_path / "named")).returncode == 0
    assert machine("files", "t", "/data/home/named").stdout == "x"


def test_push_of_nothing_is_a_usage_error(machine, tmp_path):
    said = machine("push", "t", str(tmp_path / "nope"))
    assert said.returncode == 2
    assert "not a file" in said.stderr


def test_push_to_a_missing_directory_exits_4(machine, tmp_path):
    (tmp_path / "f").write_text("x")
    assert machine("push", "t", str(tmp_path / "f"), "/data/home/no/f").returncode == 4
