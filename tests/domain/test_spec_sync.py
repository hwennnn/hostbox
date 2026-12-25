import ast
import inspect
import re
from dataclasses import fields
from pathlib import Path

import pytest

from hostbox.domain import errors, types
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime import base

SPEC = Path(__file__).parents[2] / "docs/spec"
API = (SPEC / "api.md").read_text()
DOMAIN = (SPEC / "domain.md").read_text()
MODEL = (SPEC / "lifecycle/Lifecycle.tla").read_text()
RUNTIME = (SPEC / "runtime.md").read_text()

RETRYABLE_CELLS = {
    "no": errors.Retryable.NO,
    "yes": errors.Retryable.YES,
    "read `retryable`": errors.Retryable.PER_RESPONSE,
}
RECORDS = {
    "machines": types.Machine,
    "operations": types.Operation,
    "slots": types.Slot,
    "snapshots": types.Snapshot,
    "tokens": types.Token,
    "secrets": types.Secret,
    "idempotency": types.Idempotency,
    "leases": types.Lease,
    "execs": types.Exec,
    "events": types.Event,
    "meta": types.Meta,
    "audit": types.Audit,
}


def section(page, heading):
    pattern = rf"^#+ {re.escape(heading)}\n(.*?)(?=^#|\Z)"
    return re.search(pattern, page, re.MULTILINE | re.DOTALL).group(1)


def table_rows(text):
    lines = [line for line in text.splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def ticked(text):
    return re.findall(r"`(\w+)`", text)


def model_set(name):
    body = re.search(rf"^{name}\s*==\s*\{{(.*)\}}", MODEL, re.MULTILINE).group(1)
    return set(re.findall(r'"(\w+)"', body))


def domain_tables():
    tables = {}
    for name in ("machines", "operations", "slots"):
        rows = table_rows(section(DOMAIN, f"`{name}`"))
        tables[name] = {col: row[2] for row in rows for col in ticked(row[0])}
    bullets = re.findall(r"^- `(\w+)`: (.*)$", section(DOMAIN, "Other tables"), re.M)
    for name, columns in bullets:
        tables[name] = dict(re.findall(r"`(\w+)`(?: \((.*?)\))?", columns))
    return tables


def test_error_codes_match_api_md():
    http = table_rows(section(API, "HTTP error codes"))
    assert {(c.value, c.status, c.retryable) for c in errors.HttpErrorCode} == {
        (code.strip("`"), int(status), RETRYABLE_CELLS[retryable])
        for status, code, retryable, _ in http
    }

    operation = table_rows(section(API, "Operation error codes"))
    assert {(c.value, c.retryable) for c in errors.OperationErrorCode} == {
        (code.strip("`"), retryable == "yes") for code, retryable, _ in operation
    }

    machine = table_rows(section(API, "Machine error codes"))
    assert set(errors.MachineErrorCode) == {code.strip("`") for code, _ in machine}


def test_states_match_model_and_domain_md():
    rows = table_rows(section(DOMAIN, "States"))
    resting = {row[0].strip("`") for row in rows if row[1] == "resting"}
    transitional = {row[0].strip("`") for row in rows if row[1] == "transitional"}
    api_states = re.search(r"^- `state` is one of (.*)$", API, re.MULTILINE).group(1)

    assert types.RESTING_STATES == resting == model_set("Stable") - {"absent"}
    assert types.TRANSITIONAL_STATES == transitional == model_set("Transitional")
    assert set(types.MachineState) == resting | transitional == set(ticked(api_states))
    held_still = {"snapshot", "update_egress"}
    assert set(types.OperationType) - held_still == model_set("Ops") - {"none"}


@pytest.mark.parametrize(
    ("table", "column", "enum"),
    [
        ("machines", "desired_state", types.DesiredState),
        ("machines", "priority", types.Priority),
        ("machines", "idle_action", types.IdleAction),
        ("machines", "egress_mode", types.EgressMode),
        ("operations", "type", types.OperationType),
        ("operations", "state", types.OperationState),
        ("operations", "phase", types.OperationPhase),
        ("operations", "trigger", types.OperationTrigger),
        ("snapshots", "state", types.SnapshotState),
    ],
)
def test_enums_match_domain_md(table, column, enum):
    assert set(enum) == set(ticked(domain_tables()[table][column]))


def test_records_match_domain_md():
    assert {name: {f.name for f in fields(r)} for name, r in RECORDS.items()} == {
        name: set(columns) for name, columns in domain_tables().items()
    }


def test_runtime_protocol_has_the_specs_25_methods():
    block = re.search(r"class Runtime\(Protocol\):.*?```", RUNTIME, re.DOTALL).group()
    methods = re.findall(r"def (\w+)\(", block)
    assert len(methods) == 25
    members = inspect.getmembers(base.Runtime, inspect.isfunction)
    assert set(methods) == {name for name, _ in members if not name.startswith("_")}


def test_domain_imports_no_other_layer():
    imported = set()
    for path in SPEC.parents[1].joinpath("hostbox/domain").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
    assert not {
        name
        for name in imported
        if name.startswith("hostbox.") and not name.startswith("hostbox.domain")
    }
    assert Capabilities.__module__ == "hostbox.domain.capabilities"
    assert types.Budget.__module__ == "hostbox.domain.types"
