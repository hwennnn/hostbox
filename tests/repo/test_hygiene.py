import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest
from repo_docs import OWN_PATH, ROOT

# A file of SHA-256 hashes, one a line, kept outside the repo because short words can be
# guessed back from them. `HASH` is a word, or two with a space between, that no tracked
# file may hold; `HASH PATH...` lets those files hold it; and `ok HASH` is a longer word
# that may hold one.
LIST = os.environ.get("HOSTBOX_PRIVATE_WORDS")
DOCS_SITE = f"https://{OWN_PATH.split('/')[0]}.github.io/hostbox/"
PLACEHOLDER_TAILNETS = {"tail", "tail1234", "evil", "<tailnet>"}
GONE = [
    "docs/notes",
    "docs/spikes",
    "docs/PROGRESS.md",
    "docs/TODO.md",
    "docs/spec/alternatives.md",
    "docs/spec/tickets.md",
]

WORD = re.compile(r"[A-Za-z0-9_]+")
PART = re.compile(r"(?<=[a-z])(?=[A-Z])|_")
TAILNET_ADDRESS = re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b")
SESSION_LINK = re.compile(r"\bsession_0\w{8,}")
TAILNET_NAME = re.compile(r"([\w<>-]+)\.ts\.net\b")
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
CONFLICT = re.compile(r"<{7}(?: .*)?|={7}|>{7}(?: .*)?")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read_list(text):
    """Banned hashes with their allowed paths, and exempt hashes."""
    files, fine = {}, set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, *paths = line.split()
        if key == "ok" and len(paths) == 1 and re.fullmatch("[0-9a-f]{64}", paths[0]):
            fine.add(paths[0])
        elif re.fullmatch("[0-9a-f]{64}", key):
            files[key] = set(paths)
        else:
            raise ValueError(f"invalid digest list entry on line {number}")
    return files, fine


def configured_list(path):
    try:
        files, fine = read_list(Path(path).read_text(encoding="utf-8"))
        if files:
            return files, fine
    except (OSError, ValueError):
        # A traceback can include the path, the offending line or decoded bytes.
        pass
    pytest.fail("Cannot read a valid HOSTBOX_PRIVATE_WORDS list", pytrace=False)


def tokens(text, fine=frozenset()):
    text = text.replace(f"]({DOCS_SITE})", "]()")
    for word in WORD.findall(text.replace(OWN_PATH, " ")):
        if digest(word.lower()) not in fine:
            yield word.lower()
            yield from (part.lower() for part in PART.split(word) if part)


def banned_terms(text, banned, fine=frozenset()):
    words = list(tokens(text, fine))
    terms = {*words, *map(" ".join, zip(words, words[1:], strict=False))}
    return {term for term in terms if digest(term) in banned}


def private_addresses(text):
    names = {name.lower() for name in TAILNET_NAME.findall(text)}
    links = SESSION_LINK.findall(text)
    return TAILNET_ADDRESS.findall(text) + links + sorted(names - PLACEHOLDER_TAILNETS)


def tracked_files():
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True
    )
    return [name for name in listed.stdout.split("\0") if (ROOT / name).is_file()]


def tracked_text():
    for name in tracked_files():
        data = (ROOT / name).read_bytes()
        if b"\0" not in data:
            yield name, data.decode(errors="replace")


def conflict_markers(text):
    lines = enumerate(text.splitlines(), 1)
    return [number for number, line in lines if CONFLICT.fullmatch(line)]


def leftovers(root):
    return [path for path in GONE if (root / path).exists()]


def without_fences(text):
    return re.sub(r"^```.*?^```", "", text, flags=re.M | re.S)


def anchors(text):
    seen = {}
    for heading in re.findall(r"^#{1,6} (.+)$", without_fences(text), re.MULTILINE):
        plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).lower()
        slug = re.sub(r"[^\w\- ]", "", plain).replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        yield f"{slug}-{count}" if count else slug


def broken_links(path):
    prose = re.sub(r"`[^`\n]*`", "", without_fences(path.read_text()))
    for link in LINK.findall(prose):
        if re.match(r"[a-z]+:", link):
            continue
        target, _, anchor = link.partition("#")
        resolved = (path.parent / target).resolve() if target else path
        if not resolved.exists():
            yield link
        elif anchor and resolved.suffix == ".md":
            if anchor not in set(anchors(resolved.read_text())):
                yield link


def package_text(name, text):
    """Exclude only the exact public author and documentation lines from the scan."""
    owner = OWN_PATH.split("/")[0]
    site = DOCS_SITE
    if name in {"pyproject.toml", "sdk/python/pyproject.toml"}:
        public = {
            f'authors = [{{ name = "{owner}" }}]',
            f'Homepage = "{site}"',
            f'Documentation = "{site}"',
        }
    elif name == "sdk/typescript/package.json":
        public = {f'  "author": "{owner}",', f'  "homepage": "{site}",'}
    elif name == "PACKAGE.md":
        public = {f"- [Documentation]({site})"}
    else:
        return text
    return "\n".join(line for line in text.splitlines() if line not in public)


def test_package_identity_is_allowed_only_in_its_public_fields():
    owner = OWN_PATH.split("/")[0]
    author = f'authors = [{{ name = "{owner}" }}]'
    assert package_text("pyproject.toml", author) == ""
    assert package_text("other.toml", author) == author
    extra = f"# {owner}"
    assert package_text("pyproject.toml", f"{author}\n{extra}") == extra


@pytest.mark.skipif(LIST is None, reason="HOSTBOX_PRIVATE_WORDS names no list")
def test_no_tracked_file_holds_a_banned_term():
    files, fine = configured_list(LIST)
    found = {}
    for name, text in tracked_text():
        banned = {word for word, may_hold in files.items() if name not in may_hold}
        text = package_text(name, text)
        if terms := banned_terms(f"{name}\n{text}", banned, fine):
            found[name] = sorted(digest(term)[:12] for term in terms)
    assert found == {}


def test_no_tracked_file_holds_a_private_address():
    found = {name: private_addresses(text) for name, text in tracked_text()}
    assert {name: hits for name, hits in found.items() if hits} == {}


def test_readme_is_at_most_150_lines():
    assert len((ROOT / "README.md").read_text().splitlines()) <= 150


def test_process_files_are_gone():
    assert leftovers(ROOT) == []


def test_relative_links_resolve():
    pages = [name for name in tracked_files() if name.endswith(".md")]
    broken = {name: list(broken_links(ROOT / name)) for name in pages}
    assert {name: links for name, links in broken.items() if links} == {}


def test_a_planted_word_is_found_in_every_spelling():
    banned = {digest("plantedword")}
    spellings = ("a plantedword", "PLANTEDWORD_X", "src/plantedword/x", "aPlantedword")
    for text in spellings:
        assert banned_terms(text, banned) == {"plantedword"}
    assert banned_terms("planted word", banned) == set()


def test_a_planted_pair_is_found_across_punctuation():
    banned = {digest("planted pair")}
    spellings = ("planted pair", "planted-pair", "Planted\nPair", "planted_pair")
    for text in spellings:
        assert banned_terms(text, banned) == {"planted pair"}
    assert banned_terms("planted other pair", banned) == set()


def test_a_list_names_words_the_files_that_may_hold_them_and_what_is_fine():
    word, pair, longer = map(digest, ("plantedword", "planted pair", "a_plantedword"))
    listed = f"# a comment\n\n{word} docs/a.md docs/b.md\n{pair}\nok {longer}\n"
    files, fine = read_list(listed)
    assert files == {word: {"docs/a.md", "docs/b.md"}, pair: set()}
    assert banned_terms("a_plantedword", files, fine) == set()
    assert banned_terms("b_plantedword", files, fine) == {"plantedword"}


@pytest.mark.parametrize("row", ["bad", "ok", "ok bad", f"ok {digest('x')} extra"])
def test_a_malformed_list_fails_without_echoing_the_row(row):
    with pytest.raises(ValueError, match="^invalid digest list entry on line 2$"):
        read_list(f"# comment\n{row}")


@pytest.mark.parametrize("data", [None, b"", b"fictional entry", b"\xff"])
def test_bad_private_lists_fail_without_a_traceback(tmp_path, data):
    path = tmp_path / "fictional-list"
    if data is not None:
        path.write_bytes(data)
    with pytest.raises(pytest.fail.Exception) as failed:
        configured_list(path)
    assert str(failed.value) == "Cannot read a valid HOSTBOX_PRIVATE_WORDS list"
    assert not failed.value.pytrace


def test_the_own_path_is_allowed_and_nothing_else_of_it():
    owner = OWN_PATH.split("/")[0]
    assert banned_terms(f"github.com/{OWN_PATH}/issues", {digest(owner)}) == set()
    assert banned_terms(f"github.com/{owner}/other", {digest(owner)}) == {owner}


def test_only_the_exact_docs_link_target_is_allowed():
    owner = OWN_PATH.split("/")[0]
    banned = {digest(owner)}
    assert banned_terms(f"[Docs]({DOCS_SITE})", banned) == set()
    other = DOCS_SITE.replace("/hostbox/", "/other/")
    for text in (DOCS_SITE, other, f"[Docs]({other})", f"[{owner}]({DOCS_SITE})"):
        assert banned_terms(text, banned) == {owner}


def test_a_planted_private_address_is_found():
    address = ".".join(("100", "101", "102", "103"))
    assert private_addresses(f"reach it at {address}") == [address]
    assert private_addresses("box.planted-name" + ".ts.net") == ["planted-name"]
    session = "session" + "_0123456789"
    assert private_addresses(f"/code/{session}") == [session]
    fine = "10.0.0.1, 100.20.0.1, box.tail1234.ts.net, <host>.<tailnet>.ts.net"
    assert private_addresses(fine) == []


def test_a_planted_process_file_is_found(tmp_path):
    (tmp_path / "docs/notes").mkdir(parents=True)
    (tmp_path / "docs/PROGRESS.md").write_text("log")
    assert leftovers(tmp_path) == ["docs/notes", "docs/PROGRESS.md"]


def test_planted_bad_links_are_found(tmp_path):
    (tmp_path / "other.md").write_text("# Real heading\n")
    page = tmp_path / "page.md"
    page.write_text(
        "[a](other.md) [b](other.md#real-heading) [c](https://example.com/x)\n"
        "[d](gone.md) [e](other.md#gone) `[f](gone.md)`\n"
    )
    assert list(broken_links(page)) == ["gone.md", "other.md#gone"]


def test_no_tracked_file_holds_a_merge_conflict_marker():
    found = {name: conflict_markers(text) for name, text in tracked_text()}
    assert {name: lines for name, lines in found.items() if lines} == {}


def test_a_planted_conflict_marker_is_found():
    planted = "\n".join(("a", "<" * 7 + " ours", "b", "=" * 7, "c", ">" * 7 + " x"))
    assert conflict_markers(planted) == [2, 4, 6]
    fine = "\n".join(("=" * 8, "a " + "=" * 7, "<" * 7 + "x", "# heading", "=" * 3))
    assert conflict_markers(fine) == []
