import re
from dataclasses import dataclass
from pathlib import Path

PAGE = (Path(__file__).parents[2] / "docs/spec/api.md").read_text()
CODE = re.compile(r"`([^`]+)`")
ROUTE = re.compile(r"`((?:GET|POST|PUT|PATCH|DELETE) /[^`?]*)(?:\?[^`]*)?`")


@dataclass(frozen=True)
class Row:
    routes: frozenset[str]
    arguments: str


def section(page, heading, level=2):
    bars = "#" * level
    stop = rf"^#{{1,{level}}} "
    pattern = rf"^{bars} {heading}\n(.*?)(?={stop}|\Z)"
    return re.search(pattern, page, re.MULTILINE | re.DOTALL).group(1)


def cells(text):
    for line in text.splitlines():
        if line.startswith("|"):
            yield [cell.strip() for cell in line.strip("|").split("|")]


def without_query(code):
    return code.partition("?")[0]


def page_routes(page):
    return set(ROUTE.findall(section(page, "Routes")))


def tool_rows(page):
    rows = {}
    for row in cells(section(page, "The tools", 3)):
        routes = frozenset(map(without_query, CODE.findall(row[1])))
        rows |= dict.fromkeys(CODE.findall(row[0]), Row(routes, row[2]))
    return rows


def excluded_routes(page):
    table = cells(section(page, "Routes with no tool", 3))
    return {route for row in table for route in CODE.findall(row[0])}


def admin_tools(page):
    table = cells(section(page, "Admin tools", 3))
    return {name for row in table for name in CODE.findall(row[0])}


def create_body(page):
    table = section(page, "Machines", 3).partition("Create body.")[2]
    fields = table.partition("\n\nThe guest's")[0]
    return {name for row in cells(fields) for name in CODE.findall(row[0])}


def patch_body(page):
    sentence = re.search(r"^`PATCH` takes (.*?)\. ", page, re.MULTILINE).group(1)
    return set(CODE.findall(sentence))


def row_arguments(page, row):
    named = set(CODE.findall(row.arguments)) - {"PATCH"}
    required = {name for name in named if not name.endswith("?")}
    optional = {name.removesuffix("?") for name in named - required}
    if "create body" in row.arguments:
        optional |= create_body(page)
    if "`PATCH` body" in row.arguments:
        optional |= patch_body(page)
    return required, optional
