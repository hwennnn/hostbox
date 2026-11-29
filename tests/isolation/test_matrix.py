import ast
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
SPEC = ROOT / "docs/spec/isolation.md"
ATTACKS = Path(__file__).with_name("test_attacks.py")
NETWORK_ROWS = {9, 10, 11}
EGRESS_BUILT = True
MICROVM_EGRESS_BUILT = True
NAME = re.compile(r"`((?:[\w/.-]+\.py)?(?:::)?(test_\w+))`")


def rows(spec: str) -> dict[int, str]:
    found = re.findall(r"^\| (\d+) \|.*\| ([^|]*) \|$", spec, re.MULTILINE)
    return {int(number): cell for number, cell in found}


def microvm_limits(spec: str) -> dict[int, str]:
    found = re.findall(r"^\| (\d+) \|.*\| ([^|]*) \| [^|]* \|$", spec, re.MULTILINE)
    return {int(number): cell for number, cell in found}


def on_firecracker(marks: set[str]) -> bool:
    return "docker" not in marks or "firecracker" in marks


def runs_there(reference: str, local: dict[str, set[str]]) -> bool:
    return "::" in reference or on_firecracker(local.get(reference, {"docker"}))


def firecracker_pairs(cell: str, owed: list[str]) -> list[list[str]]:
    cell, _, docker_only = cell.partition("On Docker also")
    owed = owed[: len(owed) - len(NAME.findall(docker_only))]
    tail = cell.partition("On Firecracker")[2]
    named = len(NAME.findall(tail))
    tests = owed[-named:] if named and not tail.startswith(" also") else owed
    return [tests[start : start + 2] for start in range(0, len(tests), 2)]


def defined(source: str) -> dict[str, set[str]]:
    cases = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
            marks = " ".join(ast.unparse(d) for d in node.decorator_list)
            cases[node.name] = set(re.findall(r"'(\w+)'", marks))
    return cases


def has_test(reference: str, local: dict[str, set[str]]) -> bool:
    path, _, name = reference.rpartition("::")
    if not path:
        return name in local
    return f"def {name}(" in (ROOT / path).read_text()


def problems(
    spec: str, source: str, egress=False, microvm_egress=False
) -> list[str]:
    local, found, named = defined(source), [], set()
    table, limits = rows(spec), microvm_limits(spec)
    for row, cell in table.items():
        references, path = [], ""
        for reference, name in NAME.findall(cell):
            path = reference.partition("::")[0] if ".py" in reference else path
            elsewhere = ".py" in reference or reference.startswith("::")
            references.append((f"{path}::{name}" if elsewhere else name, name))
        named |= {name for _, name in references}
        owed = [reference for reference, _ in references]
        if not owed:
            found.append(f"attack {row} names no test")
        elif not has_test(owed[0], local):
            found.append(f"attack {row} has no contained test: {owed[0]}")
        waits = row in NETWORK_ROWS and not egress
        if len(owed) < 2 and "No control" not in cell and not waits:
            found.append(f"attack {row} has no control and no stated reason")
        found += [
            f"attack {row} names a missing control: {reference}"
            for reference in owed[1:]
            if not waits and not has_test(reference, local)
        ]
        if row in NETWORK_ROWS:
            cases = local.get(owed[0], set()) if owed else set()
            for mode in ("none", "allowlist") if egress else ("none",):
                if mode not in cases:
                    found.append(f"attack {row} has no {mode} case")
        structural = limits[row].startswith("Structural")
        owes_control = not structural and "No control" not in cell
        if row in NETWORK_ROWS:
            owes_control = microvm_egress
        for contained, *control in firecracker_pairs(cell, owed):
            if contained not in local:
                continue
            if not on_firecracker(local[contained]):
                found.append(f"attack {row} has no contained test on Firecracker")
            if owes_control and not any(runs_there(name, local) for name in control):
                found.append(f"attack {row} has no control on Firecracker")
    return found + [
        f"{name} is not in the table" for name in local if name not in named
    ]


def test_every_attack_has_both_tests():
    spec = SPEC.read_text()
    assert len(rows(spec)) == 22
    built = {"egress": EGRESS_BUILT, "microvm_egress": MICROVM_EGRESS_BUILT}
    assert problems(spec, ATTACKS.read_text(), **built) == []


SPEC_ROWS = """
| 1 | a | b | Structural | `test_a_is_contained`, `test_a_harms` |
| 2 | a | b | A limit | `test_b_is_contained`. No control: nothing to remove |
| 3 | a | b | A limit | `test_d_is_contained`, `test_d_harms` |
| 9 | a | b | A rule | `test_c_is_contained`, `test_c_harms_on_a_network` |
"""
TESTS = """
def test_a_is_contained(lab): ...
@pytest.mark.runs_on('docker')
def test_a_harms(lab): ...
def test_b_is_contained(lab): ...
def test_d_is_contained(lab): ...
def test_d_harms(lab): ...
@pytest.mark.parametrize('network', ['none'])
def test_c_is_contained(lab, network): ...
"""


def test_a_pair_on_docker_alone_owes_nothing_on_firecracker():
    tests = TESTS + "".join(
        f"@pytest.mark.runs_on('docker')\ndef test_e_{n}(lab): ...\n"
        for n in ("is_contained", "harms")
    )
    row = "| 4 | a | b | Structural | `test_d_is_contained`, `test_d_harms`{}"
    pair = " `test_e_is_contained`, `test_e_harms` |\n"
    assert problems(SPEC_ROWS + row.format(". On Docker also") + pair, tests) == []
    assert problems(SPEC_ROWS + row.format(",") + pair, tests) == [
        "attack 4 has no contained test on Firecracker"
    ]


def test_a_full_table_passes():
    assert problems(SPEC_ROWS, TESTS) == []


def test_a_missing_contained_test_fails():
    source = TESTS.replace("def test_b_is_contained(lab): ...\n", "")
    assert problems(SPEC_ROWS, source) == [
        "attack 2 has no contained test: test_b_is_contained"
    ]


def test_a_missing_control_fails():
    source = TESTS.replace(
        "@pytest.mark.runs_on('docker')\ndef test_a_harms(lab): ...\n", ""
    )
    assert problems(SPEC_ROWS, source) == [
        "attack 1 names a missing control: test_a_harms"
    ]


def test_a_row_with_no_control_and_no_reason_fails():
    spec = SPEC_ROWS.replace(". No control: nothing to remove", "")
    assert problems(spec, TESTS) == [
        "attack 2 has no control and no stated reason",
        "attack 2 has no control on Firecracker",
    ]


def test_a_test_the_table_does_not_name_fails():
    assert problems(SPEC_ROWS, f"{TESTS}def test_extra(lab): ...\n") == [
        "test_extra is not in the table"
    ]


def test_a_row_with_no_contained_test_on_firecracker_fails():
    only = "@pytest.mark.runs_on('docker')\n"
    source = TESTS.replace("def test_a_is_contained", f"{only}def test_a_is_contained")
    assert problems(SPEC_ROWS, source) == [
        "attack 1 has no contained test on Firecracker"
    ]


def test_a_limit_with_no_control_on_firecracker_fails():
    source = TESTS.replace(
        "def test_d_harms", "@pytest.mark.runs_on('docker')\ndef test_d_harms"
    )
    assert problems(SPEC_ROWS, source) == ["attack 3 has no control on Firecracker"]


def test_a_gate_test_does_not_stand_in_for_a_contained_test_on_firecracker():
    gate = "tests/isolation/test_matrix.py::test_a_full_table_passes"
    spec = f"| 1 | a | b | A limit | `test_a`, in the gate `{gate}`. No control |\n"
    source = "@pytest.mark.runs_on('docker')\ndef test_a(lab): ...\n"
    assert problems(spec, source) == ["attack 1 has no contained test on Firecracker"]


ALSO_ROW = (
    "| 1 | a | b | A limit | `test_a`, `test_b`. "
    "On Firecracker also `test_c`, `test_d` |\n"
)
ALSO_TESTS = """
def test_a(lab): ...
def test_b(lab): ...
def test_c(lab): ...
def test_d(lab): ...
"""


def test_every_pair_on_a_firecracker_also_row_is_owed():
    only = "@pytest.mark.runs_on('docker')\n"
    assert problems(ALSO_ROW, ALSO_TESTS) == []
    no_contained = ALSO_TESTS.replace("def test_c", f"{only}def test_c")
    no_control = ALSO_TESTS.replace("def test_b", f"{only}def test_b")
    assert problems(ALSO_ROW, no_contained) == [
        "attack 1 has no contained test on Firecracker"
    ]
    assert problems(ALSO_ROW, no_control) == ["attack 1 has no control on Firecracker"]


def test_a_firecracker_only_pair_replaces_the_docker_pair():
    spec = ALSO_ROW.replace("On Firecracker also", "On Firecracker:")
    only = "@pytest.mark.runs_on('docker')\n"
    source = ALSO_TESTS.replace("def test_a", f"{only}def test_a")
    assert problems(spec, source.replace("def test_b", f"{only}def test_b")) == []


def test_a_test_marked_for_both_runtimes_runs_on_firecracker():
    assert on_firecracker({"docker", "firecracker"})


def test_a_structural_row_owes_no_control_on_firecracker():
    assert "attack 1" not in " ".join(problems(SPEC_ROWS, TESTS))


def test_the_network_controls_on_firecracker_fall_due_once_egress_is_built():
    assert problems(SPEC_ROWS, TESTS, microvm_egress=True) == [
        "attack 9 has no control on Firecracker"
    ]


def test_the_network_halves_fall_due_once_egress_is_built():
    assert problems(SPEC_ROWS, TESTS, egress=True) == [
        "attack 9 names a missing control: test_c_harms_on_a_network",
        "attack 9 has no allowlist case",
    ]
