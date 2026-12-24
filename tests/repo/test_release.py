import hashlib
import re
import shutil
import subprocess
from functools import partial
from textwrap import dedent

import pytest
from repo_docs import ROOT
from test_workflows import git, jobs_of

from hostbox.host import opt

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


def test_kernel_mounts_are_single_arguments(tmp_path):
    tree = tmp_path / "a checkout"
    tree.mkdir()
    shutil.copy(ROOT / "Makefile", tree)
    docker = tree / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >args\n')
    docker.chmod(0o755)
    subprocess.run(
        ["make", "kernel"],
        cwd=tree,
        env={"PATH": f"{tree}:/usr/bin:/bin"},
        check=True,
        timeout=5,
    )
    args = (tree / "args").read_text().splitlines()
    assert [args[i + 1] for i, arg in enumerate(args) if arg == "-v"] == [
        f"{tree.resolve()}/templates/kernel:/src:ro",
        f"{tree.resolve()}/templates/base/snapshot.sh:/snapshot.sh:ro",
        f"{tree.resolve()}/out/kernel:/out",
    ]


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


@pytest.mark.parametrize("change", ["", "darwin", "linux", "extra", "hidden", "kernel"])
def test_the_draft_carries_every_file_a_host_needs_and_sums_each(tmp_path, change):
    release = jobs(WORKFLOW)
    assert "scripts/release.sh" in release["tarball"]
    assert "--clients" in release["tarball"]
    assert re.search(r"^ +out/kernel\n +out/base.ext4$", release["guest"], re.MULTILINE)
    shutil.copytree(ROOT / "scripts", tmp_path / "scripts")
    shutil.copy(ROOT / "install.sh", tmp_path)
    (tmp_path / "pyproject.toml").write_text('version = "1.2.3"\n')
    (tmp_path / "hostbox/host").mkdir(parents=True)
    shutil.copy(ROOT / "hostbox/host/opt.py", tmp_path / "hostbox/host")
    (out := tmp_path / "out/release").mkdir(parents=True)
    (tmp_path / "templates/kernel").mkdir(parents=True)
    (tmp_path / "templates/kernel/pin").write_text("KERNEL_VERSION=6.1.9\n")
    names = set()
    for arch in ("amd64", "arm64"):
        guest = tmp_path / f"out/guest/guest-{arch}"
        (guest / "kernel").mkdir(parents=True)
        for path in GUEST_FILES:
            (guest / path).write_text(f"{path} {arch}")
        (guest / "release-notes.md").write_text(arch)
        if change == "kernel" and arch == "amd64":
            (guest / GUEST_FILES[0]).rename(guest / "kernel/vmlinux-6.1.8")
        if change != "linux" or arch != "arm64":
            (out / f"hostbox-1.2.3-linux-{arch}.tar.gz").write_text(arch)
        client = f"hostbox-1.2.3-client-darwin-{arch}.tar.gz"
        if change != "darwin" or arch != "amd64":
            (out / client).write_text(f"client {arch}")
        names.add(client)
        names |= {f"hostbox-1.2.3-linux-{arch}{end}" for end in GUEST_ENDS}
    (tmp_path / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$@" >gh-args\n')
    (tmp_path / "gh").chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin:/sbin", "GITHUB_REF_NAME": "v1.2.3"}
    if change == "hidden":
        (out / ".extra").touch()
    if change == "extra":
        (out / "unexpected").touch()
    if change:
        for tool in ("sha256sum", "ssh-keygen"):
            stub = tmp_path / tool
            stub.write_text("#!/bin/sh\ntouch invoked\nexit 42\n")
            stub.chmod(0o755)
        env["HOSTBOX_RELEASE_KEY"] = "fixture"
    for script in run_steps(release["draft"]):
        done = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script], cwd=tmp_path, timeout=5, env=env
        )
        if change and done.returncode:
            assert "release-sums.sh" in script
            assert (
                not (tmp_path / "invoked").exists() and not (out / "invoked").exists()
            )
            assert not (tmp_path / "gh-args").exists()
            assert not (out / "SHA256SUMS").exists()
            return
        done.check_returncode()
    assert not change
    args = (tmp_path / "gh-args").read_text().split()
    attached = {a[12:] for a in args if a.startswith("out/release/")}
    assert attached == {*names, "SHA256SUMS", "install.sh"}
    assert (
        out / "hostbox-1.2.3-linux-arm64-base.ext4"
    ).read_text() == "base.ext4 arm64"
    rows = (out / "SHA256SUMS").read_text().splitlines()
    assert len(rows) == len(names) + 1
    assert all(re.fullmatch(r"[0-9a-f]{64}  [^\s/]+", row) for row in rows)
    assert rows.pop() == f"{opt.SHA256}  {opt.ARCHIVE}"
    assert set(rows) == {
        f"{hashlib.sha256((out / name).read_bytes()).hexdigest()}  {name}"
        for name in names
    }
    digest = hashlib.sha256((out / "SHA256SUMS").read_bytes()).hexdigest()
    stamped = (out / "install.sh").read_text()
    assert "VERSION=1.2.3\n" in stamped
    assert f"SHA256={digest}\n" in stamped


@pytest.mark.parametrize("bad", [None, "", "VERSION", "SHA256", "short", "duplicate"])
def test_bad_lima_pin_stops_before_stamping(tmp_path, bad):
    (out := tmp_path / "out").mkdir()
    (out / "hostbox-test").touch()
    for name in ("install.sh", "pyproject.toml"):
        shutil.copy(ROOT / name, tmp_path)
    pin = tmp_path / "hostbox/host/opt.py"
    if bad is not None:
        pin.parent.mkdir(parents=True)
        data = (ROOT / "hostbox/host/opt.py").read_text()
        if bad == "duplicate":
            data += '\nVERSION="9.9.9"\n'
        elif bad == "short":
            data = data.replace(opt.SHA256, opt.SHA256[:-1])
        elif bad:
            data = re.sub(rf"^{bad} = .*", f'{bad} = "invalid"', data, flags=re.M)
        else:
            data = ""
        pin.write_text(data)
    done = subprocess.run(
        ["sh", ROOT / "scripts/release-sums.sh", "out"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin:/sbin"},
        timeout=5,
    )
    assert done.returncode and not (out / "SHA256SUMS").exists()
    assert not (out / "install.sh").exists()


def test_no_job_runs_on_a_mac():
    assert "macos" not in WORKFLOW.read_text()


CURL = "echo builds record in $HOSTBOX_DATA_DIR >&2; exit 22"


def release_in(tree, **env):
    """The release script in a copy, stopped by a stand-in at its first download."""
    (stubs := tree.parent / "bin").mkdir(exist_ok=True)
    for name, body in (("uname", "echo x86_64"), ("curl", CURL)):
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


def test_a_build_records_in_the_checkout_and_not_in_an_installed_hostbox(tree):
    """An installed hostbox's data belongs to root, so a build beside one ended in
    a traceback: Permission denied: '/var/lib/hostbox/builds'."""
    env = {"HOSTBOX_RELEASE_TREE": "1"}
    said = release_in(tree, **env)[0].stderr
    assert f"builds record in {tree.resolve()}/out/data\n" in said
    said = release_in(tree, **env, HOSTBOX_DATA_DIR="/elsewhere")[0].stderr
    assert "builds record in /elsewhere\n" in said


def test_a_tree_that_is_not_a_checkout_builds_only_when_asked(tree):
    done, _ = release_in(tree)
    assert done.returncode == 1 and not (tree / "out").exists()
    assert "not a checkout" in done.stderr and "HOSTBOX_RELEASE_TREE=1" in done.stderr
    done, files = release_in(tree, HOSTBOX_RELEASE_TREE="1")
    assert "building the files in this folder as they are" in done.stderr
    assert {"pyproject.toml", "junk/kept-out"} <= files
    assert not [f for f in files if f.startswith(("out/", ".git/", "._"))]


@pytest.mark.parametrize(
    "result",
    [
        "exit 42",
        ":",
        "echo dev",
        "echo dev dev agent",
        "echo dev desktop agent; exit 42",
        "echo dev desktop agent",
    ],
)
def test_only_complete_sources_reach_pack(tmp_path, result):
    script = (ROOT / "scripts/release.sh").read_text()
    section = script[
        script.index('mkdir -p "$stage/templates/source"') : script.index("clients=\n")
    ]
    stub = tmp_path / "uv"
    stub.write_text(f"#!/bin/sh\n{result}\n")
    stub.chmod(0o755)
    code = """
set -eu
stage=. uv=./uv version=1 commit=x snapshot=x image=x sum=x proxy=x name=test
tar() { :; }
entry() { echo "$1"; }
pack() { echo "$sources" > "$1.tar.gz"; }
"""
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates/egress.tar").touch()
    done = subprocess.run(
        ["sh", "-c", code + section],
        env={"PATH": "/usr/bin:/bin:/sbin"},
        cwd=tmp_path,
        timeout=5,
    )
    packed = tmp_path / "test.tar.gz"
    if result == "echo dev desktop agent":
        assert done.returncode == 0 and packed.read_text() == "dev, desktop, agent\n"
    else:
        assert done.returncode and not packed.exists()


@pytest.mark.parametrize("clients", [False, True])
def test_intermediate_sums_allow_one_platform(tmp_path, clients):
    arch = "amd64" if clients else "arm64"
    names = [f"hostbox-1.2.3-linux-{arch}.tar.gz"]
    if clients:
        names.extend(
            f"hostbox-1.2.3-client-darwin-{a}.tar.gz" for a in ("amd64", "arm64")
        )
    for name in names:
        (tmp_path / name).write_bytes(b"payload")
    subprocess.run(
        ["sh", "scripts/release-sums.sh", tmp_path],
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin:/sbin"},
        check=True,
        timeout=5,
    )
    rows = (tmp_path / "SHA256SUMS").read_text().splitlines()
    assert {line.split()[1] for line in rows} == {*names, opt.ARCHIVE}
