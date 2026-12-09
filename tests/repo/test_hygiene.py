import hashlib
import re
import subprocess

from repo_docs import ROOT

BANNED = {
    "02540942346fdfbf21a94f8b823af2ae315f20cb71721c2cc6e205097d560840",
    "3cb21734cf916bda2febd89cab7220b81efd50e540b57f628f15a5e5d05edf7a",
    "96e1de0dc64262c4d5b4303131af0e8a076495477fe087f1e4a7c6924a285285",
    "e2ebcc3cb84452e4f79e7d48958192d7de4532501492dd13a720ae7c3e179fda",
    "add92b9cde2bdbf3daaf65a0db79e9b1a7fa428b71b4d6ce38c742eb6dca0c1c",
    "9e1adfdb3b0d1064aefc09d6f7118daa76ab1eca1352adad4d4494c1dac96c40",
    "3032646694ad17bb3d630cf2942830e4faec2d9a85c962156eb54d1bbca46573",
    "ffad923c7afc100d1155fb4de849a025a9b725ffe7995bc33af8a091f60c5d68",
    "9d3508a8484ee2520ca5fe0e52eab835774efa3fe533267e914eb00ad78d2579",
    "4d7594e57f7d03f35ede2d316cda4cdb7df66b28963738e836a2f16d9fc9eb4d",
    "4aac4a81aeab9c06c0e08d1e428c9ba72fdfaa4d0abf7566d25d033497544da8",
    "2c039ac0dd93da7ddc9e7e553698c91b56b275d913abfc80aaf85b5b83916819",
    "3e865a8f1fca8d39afb548a7b2ff97019d9f12a3af0a846d4ef83b584b59fd0d",
    "57de4cf40144bdf7d00010f2f5557a7d642c2b9705309bfade167dd313e2ca93",
    "09cf980b5ff304ac11b7f6d2c5c263da2a867425798ef5cc5d2ebcf55c4fcd23",
    "e12ce8285efc67c6d93d3a122e2589ed95089bcbb775ba5634d94e2b8385db07",
    "c9ad8f2cc1294afa0ef22fc2c019ff7243cdd272b2147ddca3f34c5036b05768",
    "5a5110ebe1544b31e6d4207a419bc1deb148735f89ae984ff0a2ab809b51f1df",
    "7171b73fae682f6d9ecd7f5df1e32181db261468c2819ee5f79f0bb55c83d700",
    "90c5c2864259dca88eec1a8d631484b2e2fa9ff11e0b1d55a9c1c03848885d6f",
    "51a3d929b13e5a979fcf569f74589d1abeb026c99e5b185756fbef0608e541d7",
    "840c0d8da43281b463bb2a4ed6557a4b52b7426265849b38328c624fbb16f883",
    "46b52e5d021692a988203b3515cc14f56a2f9ed7d18d912151ac288c2b4cda21",
    "ea1b2a96a402156eb823616804c1e7485e4236f58def491efca015e94693ebe2",
    "249215fed826e1cff9368c2c7490760a16f7bd49f875d39a9f23eaf1505d076d",
    "788b26357616f05b942de01ef730af4ca32e9af141783ec6be65e812ed323ec3",
    "52de4eb02fc5d94c975ca1983e5a031f81b70cb2574fba4ee22510b072630a7b",
    "e340ba60a0f09d054bf8bec3f0a9f69249419435c9cf18643522f6b794df63f1",
    "8ee2557e227d7e81b5780cae35c2f2120c5bfd986e7f6e484b7835ac8e67102d",
    "610e87ec82b6f7214279e2907d7c038de0079794034e428b7edfad4ab1d2de7f",
    "9ff0dc3aee2bd832e315e5a74799fdf80b1f26b9daa053fecefa2b28862944be",
    "f4d5184a59a53684f8825e6fa913c5c5de5e21d6a335696018d6e0930174d1be",
    "bf558b73e117593ee94197d2afd0b695b49bb81783c3181f0c4f162bb07d6696",
    "dfb4f18de3b8014749c8710c1dfaadd973779e8c256b21d24d97840852019170",
    "b0a8eda2f2a166387e767aa2242b1b6a460f2c2253edb4690903fe964f5d0876",
    "d5ba284d01727c1f18ceb10ce85052edd2a78dbed3a4e97484d6239cfb7d69df",
    "b852a1c592f5cf1a66e69e4a3a2448bf226d7003e9355a6360cd9a4cf3e34386",
    "0d1abd8c269682a4178e7e02eea38d5754764a7de6f5426b716ba3f53e205587",
    "014c6da7092590e2c699037835253fc03d515d2bcc24406683e98c505724172f",
    "c83f1c8c9f121fc5361d2bad5ed707d67dbd799f33ec0bec9b7828569b8bec1e",
    "d9c3c671ce9302cc2dec4e2bd151b6a51963f3939c41daa870a2308f5f0ab24e",
    "9aa00ed2cfd9f364e35aa3cc3e6fee3c68ac4def63effb5e375c5e23f5a5acd2",
    "91b6c4fdff68e3be62ab8c8486f4f865f8e246b0d79d7322b0c1f6578768df40",
}
ALLOWED = {"814b24939e8923c28d40f7ae2697397a231fac5af5b1c85193c22d69d6368e49"}
ALLOWED_IN = {
    "docs/spec/api.md": {
        "57de4cf40144bdf7d00010f2f5557a7d642c2b9705309bfade167dd313e2ca93",
    },
    "uv.lock": {
        "d9c3c671ce9302cc2dec4e2bd151b6a51963f3939c41daa870a2308f5f0ab24e",
    },
}
ALLOWED_IN |= dict.fromkeys(  # the agent template installs that CLI by its name
    ["docs/spec/runtime.md", "templates/agent/Dockerfile",
     "tests/templates/test_agent.py"], ALLOWED_IN["docs/spec/api.md"],
)
ALLOWED_IN |= dict.fromkeys(  # connect adds hostbox to that MCP client by its name
    ["AGENTS.md", "docs/spec/hosts.md", "hostbox/cli/clients.py",
     "hostbox/cli/parser.py", "tests/client/test_mcp_clients.py", "SETUP.md"],
    ALLOWED_IN["docs/spec/api.md"],
)  # fmt: skip
OWN_PATH = "hwennnn/hostbox"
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


def tokens(text):
    for word in WORD.findall(text.replace(OWN_PATH, " ")):
        if digest(word.lower()) not in ALLOWED:
            yield word.lower()
            yield from (part.lower() for part in PART.split(word) if part)


def banned_terms(text, banned=BANNED, allowed=frozenset()):
    words = list(tokens(text))
    terms = {*words, *map(" ".join, zip(words, words[1:], strict=False))}
    return {term for term in terms if digest(term) in banned - allowed}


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


def test_no_tracked_file_holds_a_banned_term():
    found = {}
    for name, text in tracked_text():
        allowed = ALLOWED_IN.get(name, frozenset())
        if terms := banned_terms(f"{name}\n{text}", allowed=allowed):
            found[name] = sorted(digest(term)[:12] for term in terms)
    assert found == {}


def test_no_tracked_file_holds_a_private_address():
    found = {name: private_addresses(text) for name, text in tracked_text()}
    assert {name: hits for name, hits in found.items() if hits} == {}


def test_readme_is_under_100_lines():
    assert len((ROOT / "README.md").read_text().splitlines()) < 100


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


def test_an_allowance_covers_only_what_it_names():
    banned = {digest("plantedword")}
    assert banned_terms("plantedword", banned, allowed=banned) == set()
    assert banned_terms("plantedword", banned, allowed={digest("other")})


def test_the_own_path_is_allowed_and_nothing_else_of_it():
    owner = OWN_PATH.split("/")[0]
    assert banned_terms(f"github.com/{OWN_PATH}/issues", {digest(owner)}) == set()
    assert banned_terms(f"github.com/{owner}/other", {digest(owner)}) == {owner}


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
