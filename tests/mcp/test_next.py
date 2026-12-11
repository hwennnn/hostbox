import re
from itertools import product

import pytest
from api_page import CODE, PAGE, cells, section

from hostbox.client.client import made_here
from hostbox.domain.errors import HttpErrorCode
from hostbox.domain.types import MachineState
from hostbox.mcp.tools import TOOLS, for_scope, next_step, offered

MOST_DESCRIPTION = 600
TOOL_SETS = {
    "session": offered(), "admin": offered(admin=True), "machine": offered("m"),
    "all": for_scope("all", None), "own": for_scope("own", None),
}  # fmt: skip
ARGUMENTS = {name for tool in TOOLS for name in tool.properties}
MESSAGES = (
    "said", "snapshot x is missing", "no snapshot x", "no operation x", "no job x",
    "no file x", "no secret x",
    "template t is not on this host; run hostbox template install t",
    *(f"machine is {state}; said" for state in MachineState),
)  # fmt: skip


def next_table():
    text = section(PAGE, "What a tool tells an agent", 3)
    for codes, says in cells(text):
        for code in CODE.findall(codes):
            if code != "Code":
                yield code, set(CODE.findall(says))


@pytest.mark.parametrize("name", TOOL_SETS)
def test_every_description_is_at_most_600_characters(name):
    for tool in TOOL_SETS[name].values():
        assert len(tool.description) <= MOST_DESCRIPTION, tool.name


def test_the_table_has_every_code_the_api_can_answer():
    assert {code for code, _ in next_table()} == set(HttpErrorCode)


def test_every_next_names_what_its_row_names():
    known = {tool.name for tool in TOOLS}
    for code, named in next_table():
        by_state = code == "machine_not_running"
        said = MESSAGES[-len(MachineState) :] if by_state else MESSAGES[:1]
        steps = [
            next_step("suspend_machine", made_here(code, message, retryable), known)
            for retryable, message in product((True, False), said)
        ]
        assert all(s.endswith(".") and "\n" not in s for s in steps), code
        found = {tool for tool in named & known if tool in " ".join(steps)}
        assert found if code == "not_found" else found == named & known, code


def test_not_found_names_the_list_tool_for_the_kind_in_the_message():
    every = offered(admin=True)
    said = {
        "no machine x": "list_machines", "no snapshot x": "list_snapshots",
        "no operation x": "list_operations",
        "no job here by that id: list the machine's jobs": "list_jobs",
        "no file agent can read at /x": "list_files",
    }  # fmt: skip
    for message, tool in said.items():
        step = next_step("get_machine", made_here("not_found", message, False), every)
        assert re.search(rf"\b{tool}\b", step), message
    template = "template dev is not on this host; run hostbox template build dev"
    step = next_step("create_machine", made_here("not_found", template, False), every)
    assert "hostbox command in the message" in step and "person" in step


def test_a_snapshot_that_cannot_be_used_says_to_delete_a_missing_one():
    said = made_here("operation_conflict", "snapshot s is missing: delete it", False)
    step = next_step("create_machine", said, offered(admin=True))
    assert "delete_snapshot" in step and "get_machine" not in step
    assert "list_snapshots" in next_step("create_machine", said, for_scope("own", None))


def test_no_room_says_a_smaller_machine_a_delete_or_the_queue():
    said = made_here("no_capacity", "no room for it now: it reserves", True)
    step = next_step("create_machine", said, offered())
    assert all(w in step for w in ("smaller memMiB", "delete_machine", "failFast"))
    assert step.startswith("Call create_machine again without failFast")


@pytest.mark.parametrize("name", TOOL_SETS)
def test_every_next_names_only_tools_its_scope_has(name):
    tools = TOOL_SETS[name]
    codes = {code for code, _ in next_table()}
    for tool, code, retryable, message in product(
        tools, codes, (True, False), MESSAGES
    ):
        step = next_step(tool, made_here(code, message, retryable), tools)
        named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", step)) - ARGUMENTS
        assert named <= set(tools), (tool, code, retryable, step)


def test_a_browser_starved_or_crashed_says_to_close_or_open_the_tab_again():
    tools, said = offered(), "the kernel killed 3 processes in m for want of memory"
    step = next_step("browser_snapshot", made_here("operation_conflict", said, False),
                     tools)  # fmt: skip
    assert "browser_tab" in step and "get_machine" not in step, step
    said = "the page in the current tab crashed"
    refused = made_here("operation_conflict", said, False)
    step = next_step("browser_click", refused, tools)
    assert step.index("browser_tab") < step.index("browser_navigate"), step
    assert "get_machine" not in step, step


def test_a_browser_that_ended_says_to_start_the_desktop_again():
    for said in ("the browser in m has ended: desktop_start starts it again with "
                 "the tabs it last wrote",
                 "the browser in m has ended after the kernel killed 2 processes in m "
                 "for want of memory"):  # fmt: skip
        refused = made_here("operation_conflict", said, False)
        step = next_step("browser_snapshot", refused, offered())
        assert "desktop_start" in step and "browser_tab" not in step, step


def test_a_browser_call_past_its_deadline_says_call_again_or_look_first():
    late = "the browser in m did not answer within 30 s"
    step = next_step("browser_snapshot", made_here("operation_conflict", late, True),
                     offered())  # fmt: skip
    assert step.startswith("Call browser_snapshot again") and "get_" not in step, step
    step = next_step("browser_click", made_here("operation_conflict", late, False),
                     offered())  # fmt: skip
    assert step.index("browser_snapshot") < step.index("browser_click"), step
    assert "get_machine" not in step, step
