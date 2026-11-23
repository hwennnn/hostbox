import hashlib
import re
import shutil
import subprocess
from functools import partial
from textwrap import dedent

import pytest
from repo_docs import ROOT
from test_workflows import git, jobs_of

WORKFLOW = ROOT / ".github/workflows/release.yml"
CHECK = ROOT / ".github/workflows/check.yml"
GATES = ("check", "docker", "isolation", "install", "kvm")
GUEST_ENDS = (".tar.gz", "-vmlinux-6.1.9", "-base.ext4")
GUEST_FILES = ("kernel/vmlinux-6.1.9", "kernel/vmlinux-6.1.9.config", "base.ext4")


def jobs(path):
    return {job.split(":", 1)[0].strip(): job for job in jobs_of(path.read_text())}


def paths_script(job):
    (step,) = [
        s
        for s in re.split(r"^      - ", job, flags=re.MULTILINE)
        if s.startswith("id: paths")
    ]
    return dedent(step.split("run: |\n", 1)[1])


def test_only_a_tag_or_a_person_starts_a_release():
    trigger = re.search(r"^on:\n((?:  .*\n)+)", WORKFLOW.read_text(), re.MULTILINE)[1]
    events = re.findall(r"^  ([\w-]+):", trigger, re.MULTILINE)
    assert events == ["push", "workflow_dispatch"]
    assert re.search(r'^    tags: \["v\*"\]$', trigger, re.MULTILINE)
    assert "branches" not in trigger


def test_the_draft_waits_for_the_five_gates_on_the_tagged_commit():
    release = jobs(WORKFLOW)
    needs = re.search(r"^    needs: \[(.*)\]$", release["draft"], re.MULTILINE)[
        1
    ].split(", ")
    assert "gates" in needs
    assert "uses: ./.github/workflows/check.yml" in release["gates"]
    assert re.search(r"^      release: true$", release["gates"], re.MULTILINE)
    check = jobs(CHECK)
    assert set(GATES) <= set(check)
    for name in GATES:
        assert "continue-on-error" not in check[name], name
        condition = re.search(r"^    if: (.*)$", check[name], re.MULTILINE)
        assert not condition or "pull_request.draft" in condition[1], name


@pytest.mark.parametrize("name", GATES)
@pytest.mark.parametrize(("release", "changed"), [("true", "true"), ("", "false")])
def test_a_release_runs_every_gate_whatever_the_tag_changed(
    tmp_path, name, release, changed
):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    (repo / "notes.md").write_text("x")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "docs")
    output = tmp_path / "output"
    env = {"GITHUB_OUTPUT": str(output), "PATH": "/usr/bin:/bin", "RELEASE": release}
    script = paths_script(jobs(CHECK)[name])
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script], cwd=repo, check=True, env=env
    )
    assert output.read_text() == f"changed={changed}\n"


def test_the_workflow_makes_a_draft_and_never_publishes():
    text = WORKFLOW.read_text()
    draft = jobs(WORKFLOW)["draft"]
    assert re.search(r"gh release create .*--draft", draft)
    assert "--draft=false" not in text
    assert "gh release edit" not in text
    assert "gh api" not in text
    assert "if: startsWith(github.ref, 'refs/tags/v')" in draft


def run_steps(job):
    for step in re.split(r"^      - ", job, flags=re.MULTILINE)[1:]:
        if found := re.search(r"run: (?:\|\n((?: {10}.*\n|\n)+)|(.+))", step):
            yield dedent(found[1] or found[2])


def test_the_draft_carries_every_file_a_host_needs_and_sums_each(tmp_path):
    release = jobs(WORKFLOW)
    assert "scripts/release.sh" in release["tarball"]
    assert "--clients" in release["tarball"]
    assert re.search(r"^ +out/kernel\n +out/base.ext4$", release["guest"], re.MULTILINE)
    shutil.copytree(ROOT / "scripts", tmp_path / "scripts")
    shutil.copy(ROOT / "install.sh", tmp_path)
    (tmp_path / "pyproject.toml").write_text('version = "1.2.3"\n')
    (out := tmp_path / "out/release").mkdir(parents=True)
    names = set()
    for arch in ("amd64", "arm64"):
        guest = tmp_path / f"out/guest/guest-{arch}"
        (guest / "kernel").mkdir(parents=True)
        for path in GUEST_FILES:
            (guest / path).write_text(f"{path} {arch}")
        (guest / "release-notes.md").write_text(arch)
        (out / f"hostbox-1.2.3-linux-{arch}.tar.gz").write_text(arch)
        names |= {f"hostbox-1.2.3-linux-{arch}{end}" for end in GUEST_ENDS}
    (tmp_path / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$@" >gh-args\n')
    (tmp_path / "gh").chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin:/sbin", "GITHUB_REF_NAME": "v1.2.3"}
    for script in run_steps(release["draft"]):
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script], cwd=tmp_path, check=True, env=env
        )
    args = (tmp_path / "gh-args").read_text().split()
    attached = {a[12:] for a in args if a.startswith("out/release/")}
    assert attached == {*names, "SHA256SUMS", "install.sh"}
    assert (
        out / "hostbox-1.2.3-linux-arm64-base.ext4"
    ).read_text() == "base.ext4 arm64"
    assert set((out / "SHA256SUMS").read_text().split()[1::2]) == names
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out, check=True, env=env)
    digest = hashlib.sha256((out / "SHA256SUMS").read_bytes()).hexdigest()
    stamped = (out / "install.sh").read_text()
    assert "VERSION=1.2.3\n" in stamped
    assert f"SHA256={digest}\n" in stamped


def test_no_job_runs_on_a_mac():
    assert "macos" not in WORKFLOW.read_text()



def release_in(tree, **env):
    """The release script in a copy, stopped by a stand-in at its first download."""
    (stubs := tree.parent / "bin").mkdir(exist_ok=True)
    for name, body in (("uname", "echo x86_64"), ("curl", "exit 22")):
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
        (stubs / name).chmod(0o755)
    env |= {"PATH": f"{stubs}:/usr/bin:/bin", "HOSTBOX_OLD_SNAPSHOT": "1"}
    argv = ["sh", "scripts/release.sh"]
    done = subprocess.run(argv, cwd=tree, env=env, capture_output=True, text=True)
    src = tree / "out/release/src"
    return done, {str(p.relative_to(src)) for p in src.rglob("*") if p.is_file()}


@pytest.fixture
def tree(tmp_path):
    """The script and the pin, with a file git ignores and an AppleDouble file."""
    shutil.copytree(ROOT / "scripts", tmp_path / "tree/scripts")
    (tree := tmp_path / "tree").joinpath("templates/base").mkdir(parents=True)
    shutil.copy(ROOT / "templates/base/snapshot.sh", tree / "templates/base")
    (tree / "pyproject.toml").write_text('version = "1.2.3"\n')
    (tree / ".gitignore").write_text("junk/\n")
    (tree / "junk").mkdir()
    (tree / "junk/kept-out").write_text("x")
    (tree / "._pyproject.toml").write_bytes(b"\x00\x05\x16\x07")
    return tree


def test_a_release_holds_only_what_the_commit_holds(tree):
    git(tree, "init", "-q", "-b", "main")
    git(tree, "add", "scripts", "templates", "pyproject.toml", ".gitignore")
    git(tree, "commit", "-q", "-m", "release")
    done, _ = release_in(tree)
    assert done.returncode == 1 and not (tree / "out").exists()
    assert "._pyproject.toml" in done.stderr and "HOSTBOX_RELEASE_TREE=1" in done.stderr
    (tree / "._pyproject.toml").unlink()
    (tree / "pyproject.toml").write_text('version = "9.9.9"\n')
    assert "M pyproject.toml" in release_in(tree)[0].stderr
    git(tree, "checkout", "-q", "pyproject.toml")
    done, files = release_in(tree)
    run = partial(subprocess.run, cwd=tree, capture_output=True, text=True)
    commit = run(["git", "rev-parse", "HEAD"]).stdout.strip()
    assert f"release: building commit {commit}" in done.stderr
    assert files == set(run(["git", "ls-files"]).stdout.split())
    assert '"commit": "%s"' in (ROOT / "scripts/release.sh").read_text()


def test_a_tree_that_is_not_a_checkout_builds_only_when_asked(tree):
    done, _ = release_in(tree)
    assert done.returncode == 1 and not (tree / "out").exists()
    assert "not a checkout" in done.stderr and "HOSTBOX_RELEASE_TREE=1" in done.stderr
    done, files = release_in(tree, HOSTBOX_RELEASE_TREE="1")
    assert "building the files in this folder as they are" in done.stderr
    assert {"pyproject.toml", "junk/kept-out"} <= files
    assert not [f for f in files if f.startswith(("out/", ".git/", "._"))]
