from types import SimpleNamespace

import pytest
from api_page import PAGE, admin_tools, excluded_routes, page_routes, tool_rows
from cli_rig import Rig
from mcp_agent import Agent

from hostbox.api.app import create_app
from hostbox.daemon import host_from

MACHINES_HEADING = "### Machines\n"
TOOLS_TABLE = "| Tool | Routes | Arguments | Returns |\n|---|---|---|---|\n"
ROW = "| `reboot_machine` | {route} | `machine` | The machine |\n"
PLANTED = "POST /v1/machines/{id}/reboot"
SCREENSHOT = "POST /v1/machines/{id}/desktop/actions"


@pytest.fixture(scope="module")
def served():
    host = host_from({})
    store = SimpleNamespace(meta=SimpleNamespace(install_id="i"))  # names the cookies
    app = create_app(store, None, host, "hbo_t")
    return {f"{m} {r.path}" for r in app.routes for m in getattr(r, "methods", {"GET"})}


@pytest.fixture(params=[False, True], ids=["default", "admin"])
def admin(request):
    return request.param


@pytest.fixture
def offered(tmp_path, admin):
    connected = Agent(Rig(tmp_path).env(), *(["--admin"] if admin else []))
    yield set(connected.tools())
    connected.close()


def unclaimed(page):
    named = {route for row in tool_rows(page).values() for route in row.routes}
    return page_routes(page) - named - excluded_routes(page)


def unbacked(page):
    routes = page_routes(page)
    return {
        name for name, row in tool_rows(page).items()
        if not row.routes or not row.routes <= routes
    }  # fmt: skip


def routed(served, page):
    return {name for name, row in tool_rows(page).items() if row.routes <= served}


def differences(offered, served, page, admin):
    rows = tool_rows(page)
    held_back = set() if admin else admin_tools(page)
    due = routed(served, page) - held_back
    claimed = {r for name in offered & rows.keys() for r in rows[name].routes}
    behind_flag = {r for name in held_back for r in rows[name].routes}
    return {
        "served, no offered tool": (
            served - claimed - excluded_routes(page) - behind_flag
        ),
        "routes served, tool not offered": due - offered,
        "tool offered, routes not served": offered - due,
    }


def rows_routes(page):
    return {route for row in tool_rows(page).values() for route in row.routes}


def clean(found):
    return not any(found.values())


def test_the_page_parses_into_the_routes_it_shows():
    routes = page_routes(PAGE)
    assert {
        "GET /healthz", "GET /v1/machines", "GET /v1/operations/{id}",
        "GET /v1/operations", "PUT /v1/machines/{id}/files",
        "GET /v1/machines/{id}/metrics", "DELETE /v1/secrets/{name}",
        "GET /v1/machines/{id}/vnc",
    } <= routes  # fmt: skip
    assert not any("?" in route for route in routes)
    rows = tool_rows(PAGE)
    assert rows["exec"].routes == {"POST /v1/machines/{id}/exec"}
    assert rows["kill_job"].routes == rows["start_job"].routes
    assert len(rows["wait_job"].routes) == 3
    assert {"POST /v1/pair", "POST /v1/admin/pair"} <= excluded_routes(PAGE)


def test_every_route_in_api_md_has_a_tool_or_an_exclusion():
    assert unclaimed(PAGE) == set()


def test_a_route_written_on_the_page_without_a_tool_fails():
    row = f"{MACHINES_HEADING}\n| `{PLANTED}` | yes | Reboot |\n"
    assert unclaimed(PAGE.replace(MACHINES_HEADING, row)) == {PLANTED}


def test_every_tool_names_a_route_in_api_md():
    assert unbacked(PAGE) == set()
    assert excluded_routes(PAGE) <= page_routes(PAGE)


@pytest.mark.parametrize("route", ["", f"`{PLANTED}`"])
def test_a_tool_row_without_a_real_route_fails(route):
    planted = PAGE.replace(TOOLS_TABLE, TOOLS_TABLE + ROW.format(route=route))
    assert "reboot_machine" in tool_rows(planted)
    assert unbacked(planted) == {"reboot_machine"}


def test_server_offers_exactly_the_tools_whose_routes_are_served(
    offered, served, admin
):
    assert clean(differences(offered, served, PAGE, admin))


def test_the_flag_decides_the_admin_tools(offered, served, admin):
    names = admin_tools(PAGE)
    assert names == {"drain_host", "reap_now", "delete_snapshot"}
    assert (names <= offered) is admin
    found = differences(offered ^ names, served, PAGE, admin)
    side = "routes served, tool not offered" if admin else (
        "tool offered, routes not served"
    )
    assert found[side] == names


def test_a_planted_route_without_a_tool_fails(offered, served, admin):
    found = differences(offered, served | {PLANTED}, PAGE, admin)
    assert found["served, no offered tool"] == {PLANTED}
    found = differences(offered - {"desktop_action"}, served, PAGE, admin)
    assert "desktop_action" in found["routes served, tool not offered"]


def test_a_withheld_tool_cannot_hide_its_served_route(offered, served, admin):
    both = f"`{PLANTED}`, `{SCREENSHOT}`"
    page = PAGE.replace(TOOLS_TABLE, TOOLS_TABLE + ROW.format(route=both))
    assert rows_routes(page) >= {PLANTED, SCREENSHOT}
    assert SCREENSHOT in served
    found = differences(offered, served | {PLANTED}, page, admin)
    assert found["served, no offered tool"] == {PLANTED}


def test_a_tool_offered_before_its_route_is_served_fails(offered, served, admin):
    found = differences(offered, served - {"DELETE /v1/machines/{id}"}, PAGE, admin)
    assert found["tool offered, routes not served"] == {"delete_machine"}
    found = differences(offered, served - {SCREENSHOT}, PAGE, admin)
    assert found["tool offered, routes not served"] == {"desktop_action"}


def test_a_tool_is_due_only_when_all_its_routes_are_served(served):
    assert "wait_job" in routed(served, PAGE)
    lease = "DELETE /v1/machines/{id}/activity-leases/{leaseId}"
    assert "wait_job" not in routed(served - {lease}, PAGE)
