import re

from repo_docs import ROOT

README = (ROOT / "README.md").read_text()
SECURITY = (ROOT / "SECURITY.md").read_text()
DOCKER_SENTENCE = (
    "on Docker, run only code you would run on that host as an unprivileged user."
)
ADVISORY = "https://github.com/hwennnn/hostbox/security/advisories/new"
ENDS = re.compile(r"(?<=[.!?])\**\s+|\n\s*\n|\n(?=[-#*\d])")


def sentences(text):
    return [" ".join(part.split()) for part in ENDS.split(text) if part.strip()]


def docker_as_a_wall(text):
    named = [line for line in sentences(text) if "docker" in line.lower()]
    claims = [line for line in named if re.search("sandbox|isolat", line, re.I)]
    return [line for line in claims if "shared kernel" not in line.lower()]


def test_readme_has_the_docker_sentence():
    assert DOCKER_SENTENCE in README


def test_readme_does_not_call_docker_a_sandbox():
    assert docker_as_a_wall(README) == []


def test_a_planted_claim_about_docker_is_found():
    planted = "It is safe.\n\nDocker gives each\nmachine a sandbox. Docker is fast."
    assert docker_as_a_wall(planted) == ["Docker gives each machine a sandbox."]
    assert docker_as_a_wall("- Docker isolates machines\n- It is fast\n") != []
    assert docker_as_a_wall("Docker is a shared kernel, not a sandbox.") == []


def test_readme_says_firecracker_is_not_shown():
    said = [line for line in sentences(README) if "Firecracker" in line]
    assert any("designed, not shown" in line for line in said)


def test_security_md_names_a_contact():
    report = SECURITY.split("## Report a vulnerability")[1].split("## ")[0]
    assert ADVISORY in report
