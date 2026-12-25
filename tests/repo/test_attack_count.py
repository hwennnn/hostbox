import re

from repo_docs import ROOT

ISOLATION = (ROOT / "docs/spec/isolation.md").read_text()
DOCS = [ROOT / "README.md", ROOT / "AGENTS.md", *sorted((ROOT / "docs").rglob("*.md"))]
COUNT = re.compile(r"\b(\d+) attacks\b")


def attack_rows(spec: str) -> list[int]:
    table = spec.split("\n## The attacks\n")[1].split("\n## ")[0]
    return [int(n) for n in re.findall(r"^\| (\d+) \|", table, re.MULTILINE)]


def miscounts(text: str, rows: int) -> list[str]:
    return [found[0] for found in COUNT.finditer(text) if int(found[1]) != rows]


def test_the_attack_table_is_numbered_from_one_without_a_gap():
    rows = attack_rows(ISOLATION)
    assert rows == list(range(1, len(rows) + 1))


def test_every_count_of_attacks_matches_the_table():
    rows = len(attack_rows(ISOLATION))
    wrong = {doc.relative_to(ROOT).as_posix(): miscounts(doc.read_text(), rows)
             for doc in DOCS}  # fmt: skip
    assert {doc: found for doc, found in wrong.items() if found} == {}


def test_a_count_that_differs_from_the_table_is_found():
    assert miscounts("The suite: 19 attacks, and 22 attacks.", 22) == ["19 attacks"]
    assert miscounts("Attacks 9 and 11 depend on it.", 22) == []
