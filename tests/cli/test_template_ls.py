"""`hostbox template ls` says what each version takes and what names it."""

import json

from hostbox.cli.main import main
from hostbox.client.client import Client

LISTING = {"templates": [
    {"id": "base", "version": "aaaaaaaaaaaa", "minMemMiB": 256, "bytes": 629145600,
     "machines": 2, "snapshots": 1},
    {"id": "dev", "version": "bbbbbbbbbbbb", "minMemMiB": 1024, "bytes": 2254857830,
     "machines": 0, "snapshots": 0},
    {"id": "own", "version": "cccccccccccc", "minMemMiB": 512, "bytes": None,
     "machines": 1, "snapshots": 0},
    {"id": "dev", "version": "dddddddddddd", "minMemMiB": 1024, "bytes": 2254857830,
     "machines": 0, "snapshots": 0, "beforeInstall": True},
]}  # fmt: skip


class Stub:
    def __init__(self):
        self.asked = []

    def request(self, method, path, **_):
        self.asked.append((method, path))
        return LISTING

    def close(self):
        pass


def test_each_version_has_its_size_memory_and_users(monkeypatch, capsys):
    stub = Stub()
    monkeypatch.setattr(Client, "from_env", lambda: stub)
    assert main(["template", "ls"]) == 0
    assert stub.asked == [("GET", "/v1/templates")]
    assert capsys.readouterr().out.splitlines() == [
        "base  aaaaaaaaaaaa  600 MiB  256 MiB min  used by 2 machines, 1 snapshot",
        "dev   bbbbbbbbbbbb  2.1 GiB  1024 MiB min  unused",
        "own   cccccccccccc  size unknown  512 MiB min  used by 1 machine, 0 snapshots",
        "dev   dddddddddddd  2.1 GiB  1024 MiB min  unused  before this install",
    ]


def test_json_is_the_listing(monkeypatch, capsys):
    monkeypatch.setattr(Client, "from_env", Stub)
    assert main(["template", "ls", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == LISTING
