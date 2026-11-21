import re
import shlex
from dataclasses import replace
from datetime import UTC, datetime

from test_lifecycle_contract import serving
from test_pool_page import running

from hostbox.api import dashboard, wire
from hostbox.cli.parser import build
from hostbox.domain.types import MachineState
from hostbox.store.store import Store
from hostbox.web.page import SCRIPT

NEED = re.compile(
    r'<div class="need"><span class="dot (\w*)"></span><div><b>(.*?)</b><p>(.*?)</p>'
    r'</div><div class="do"><code>(.*?)</code>'
    r'<button class="btn" data-copy="(.*?)">Copy</button></div></div>'
)


def needs(owner):
    page = owner.get("/").text
    return [(dot, what, command) for dot, what, _, command, _ in NEED.findall(page)]


def test_needs_you_has_one_item_for_each_thing_to_act_on(tmp_path):
    store = Store(tmp_path / "db")
    with serving(store, slots=1) as owner:
        assert "Nothing needs you" in owner.get("/").text
        assert needs(owner) == []
        running(owner, "first")
        owner.post("/v1/machines", json={"name": "second"})
        for name, days in (("brief", 1), ("month", 30)):
            owner.post("/v1/admin/tokens", json={"name": name, "expiresInDays": days})
        sent = {"name": "broken", "desiredState": "stopped"}
        made = owner.post("/v1/machines", json=sent).json()["machineId"]
        with store.transaction() as tx:
            broke = replace(
                tx.machine(made), state=MachineState.ERROR,
                last_error_at=datetime.now(UTC), last_error_code="disk_missing",
                last_error_message="its disk is gone",
            )  # fmt: skip
            tx.write_machine(broke)
        found = needs(owner)
        assert [command for *_, command in found] == [
            "hostbox rm broken",
            "hostbox token create brief-2 --max-machines 4 --expires 1d",
            "hostbox pool",
        ]  # fmt: skip
        assert [dot for dot, *_ in found] == ["r", "a", "v"]
        assert "1 machine waiting for a slot" in found[2][1]
        page = owner.get("/").text
        assert "Nothing needs you" not in page
        # Once in the table's line, and in the item's command and its copy.
        assert page.count("hostbox rm broken") == 3
    store.close()


def lasts(token):
    at = [datetime.fromisoformat(token[k]) for k in ("createdAt", "expiresAt")]
    return round((at[1] - at[0]).total_seconds())


class Sent:
    url = "http://127.0.0.1:1"

    def __init__(self, owner):
        self.owner = owner

    def create_token(self, body):
        answer = self.owner.post("/v1/admin/tokens", json=body)
        assert answer.status_code == 201, answer.text
        return answer.json()


def test_the_expiry_command_makes_a_token_with_the_same_reach(tmp_path, capsys):
    store = Store(tmp_path / "db")
    with serving(store) as owner:
        made = running(owner, "only")
        long = "a" * 60 + "-b1"
        for body in (
            {"name": "brief", "maxMachines": 2, "expiresInDays": 1},
            {"name": long, "scope": "machine", "machineId": made, "expiresInDays": 1},
            {"name": "wide", "scope": "all", "expiresInDays": 1},
        ):  # fmt: skip
            assert owner.post("/v1/admin/tokens", json=body).status_code == 201
        before = {t["name"]: t for t in owner.get("/v1/admin/tokens").json()["tokens"]}
        commands = [command for *_, command in needs(owner)]
        assert len(commands) == 3
        for command in commands:
            args = build().parse_args(shlex.split(command)[1:] + ["--json"])
            args.run(Sent(owner), args)
        capsys.readouterr()
        after = {t["name"]: t for t in owner.get("/v1/admin/tokens").json()["tokens"]}
        for name, was in before.items():
            new = after[name[:61] + "-2"]
            for field in ("scope", "machineId", "maxMachines"):
                assert new[field] == was[field], (name, field)
            assert lasts(new) == lasts(was), name
    store.close()


def test_the_expiry_command_names_a_token_no_live_one_has(tmp_path, capsys):
    store = Store(tmp_path / "db")
    with serving(store) as owner:
        for name, days in (("brief", 1), ("brief-2", 30)):
            owner.post("/v1/admin/tokens", json={"name": name, "expiresInDays": days})
        named = lambda: sorted(shlex.split(c)[3] for *_, c in needs(owner))  # noqa: E731
        for wanted in (["brief-3"], ["brief-3-2", "brief-4"]):
            assert named() == wanted
            for *_, command in needs(owner):
                args = build().parse_args(shlex.split(command)[1:] + ["--json"])
                args.run(Sent(owner), args)
        capsys.readouterr()
        for name in ("x" * 63, "x" * 62 + "y"):
            owner.post("/v1/admin/tokens", json={"name": name, "expiresInDays": 1})
        assert {"x" * 61 + "-2", "x" * 61 + "-3"} <= set(named())
    store.close()


def test_a_drain_and_a_public_address_each_need_you(tmp_path, monkeypatch):
    plain = wire.host
    public = {"url": "https://box.example/mcp", "reach": "public"}
    monkeypatch.setattr(dashboard.wire, "host", lambda s: plain(s) | {"mcp": public})
    store = Store(tmp_path / "db")
    with serving(store) as owner:
        owner.post("/v1/admin/drain", json={})
        assert [command for *_, command in needs(owner)] == [
            "hostbox token ls", "hostbox admin drain --resume",
        ]  # fmt: skip
    store.close()


def test_the_page_has_one_event_stream_and_draws_only_grey_lines(tmp_path):
    assert SCRIPT.count("/v1/events/stream") == 1
    assert "EventSource" not in SCRIPT and "gradient" not in SCRIPT.lower()
    store = Store(tmp_path / "db")
    with serving(store) as owner:
        page = owner.get("/").text
        for chart in ("s-mem", "s-cpu"):
            assert f'<div class="spark" id="{chart}"' in page
        assert '<div class="feed" id="feed">' in page and 'id="fresh"' in page
    store.close()


def test_an_owner_credential_near_its_end_says_to_connect_again(tmp_path):
    store = Store(tmp_path / "db")
    with serving(store) as owner:
        body = {"name": "owner-0123456789", "scope": "owner", "expiresInDays": 1}
        assert owner.post("/v1/admin/tokens", json=body).status_code == 201
        assert owner.get("/").status_code == 200
        [(dot, what, command)] = needs(owner)
        assert what.startswith("owner-0123456789 expires in")
        assert command == "hostbox connect ssh://USER@ADDR --owner"
    store.close()
