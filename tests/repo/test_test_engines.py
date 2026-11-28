import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]


def test_a_test_engine_with_its_own_start_runs_the_engines_too():
    """An Engine that never ran its parent's start has no socket, so its first
    request fails before it reaches the engine and the test using it proves
    nothing."""
    missing = []
    for path in sorted(TESTS.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.ClassDef):
                continue
            names = [b.id for b in node.bases if isinstance(b, ast.Name)]
            if "Engine" not in names:
                continue
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                    if "super().__init__(" not in ast.unparse(item):
                        missing.append(f"{path.relative_to(TESTS)}:{node.name}")
    assert missing == []
