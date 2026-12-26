import re
import subprocess
from textwrap import dedent

import pytest
from repo_docs import ROOT

WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
CHECK = ROOT / ".github/workflows/check.yml"
RELEASE = ROOT / ".github/workflows/release.yml"
CALLS = re.compile(r"^    uses: \./(\.github/workflows/[\w-]+\.yml)$", re.MULTILINE)
JOB = re.compile(r"^  [\w-]+:\n(?:(?:    .*)?\n)*", re.MULTILINE)
named = pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda path: path.name)


def jobs_of(text):
    return JOB.findall(text.split("\njobs:\n", 1)[1])


def steps_of_check():
    (job,) = [j for j in jobs_of(CHECK.read_text()) if j.startswith("  check:\n")]
    return re.split(r"^      - ", job, flags=re.MULTILINE)[1:]


def git(repo, *arguments):
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    subprocess.run(["git", *who, *arguments], cwd=repo, check=True, capture_output=True)


def pull_request_merge(repo, paths):
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    git(repo, "checkout", "-q", "-b", "pr")
    for path in paths:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("x")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "change")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "pr")


@named
def test_every_workflow_is_read_only(workflow):
    text = workflow.read_text()
    assert re.search(r"^permissions:\n  contents: read\n", text, re.MULTILINE)
    assert "write-all" not in text
    writers = [job for job in jobs_of(text) if re.search(r":\s*write", job)]
    assert not re.search(r":\s*write", text.split("\njobs:\n", 1)[0])
    if workflow != RELEASE:
        assert not writers
        return
    (draft,) = writers
    assert draft.startswith("  draft:\n")
    assert "    permissions:\n      contents: write\n    steps:\n" in draft
    assert len(re.findall(r":\s*write", draft)) == 1


@named
def test_every_job_has_a_timeout(workflow):
    jobs = jobs_of(workflow.read_text())
    assert jobs
    for job in jobs:
        called = CALLS.search(job)
        if called:
            assert (ROOT / called[1]) in WORKFLOWS, job
            continue
        assert re.search(r"^    timeout-minutes: \d+$", job, re.MULTILINE), job


@named
def test_no_workflow_runs_on_pull_request_target(workflow):
    assert "pull_request_target" not in workflow.read_text()


def test_main_skips_docs_but_pr_checks_have_no_path_filter():
    trigger = CHECK.read_text().split("\njobs:\n", 1)[0]
    assert steps_of_check()
    push = "  push:\n    branches: [main]\n    paths-ignore: ['docs/**', '**/*.md']"
    assert push in trigger
    pr = re.search(r"^  pull_request:\n(?:    .*\n)+", trigger, re.MULTILINE)
    assert pr and "paths" not in pr[0]
    assert "group: check-${{ github.workflow }}-${{ github.ref }}" in trigger


def test_a_docs_only_change_runs_nothing_after_the_path_step():
    checkout, paths, *rest = steps_of_check()
    assert checkout.startswith("uses: actions/checkout")
    assert "fetch-depth: 2" in checkout
    assert paths.startswith("id: paths")
    assert rest
    for step in rest:
        assert step.startswith("if: steps.paths.outputs.changed == 'true'"), step


@pytest.mark.parametrize(
    ("paths", "changed"),
    [
        (["docs/spec/api.md"], "false"),
        (["docs/spikes/run.log"], "false"),
        (["README.md"], "false"),
        (["hostbox/deep/notes.md"], "false"),
        (["docs/spec/api.md", "hostbox/app.py"], "true"),
        (["hostbox/app.py"], "true"),
        (["docs.py"], "true"),
        ([".github/workflows/check.yml"], "true"),
    ],
)
def test_the_path_step_sees_anything_but_docs(tmp_path, paths, changed):
    repo = tmp_path / "repo"
    repo.mkdir()
    pull_request_merge(repo, paths)
    output = tmp_path / "output"
    script = dedent(steps_of_check()[1].split("run: |\n", 1)[1])
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=repo,
        check=True,
        env={"GITHUB_OUTPUT": str(output), "PATH": "/usr/bin:/bin"},
    )
    assert output.read_text() == f"changed={changed}\n"


def test_main_checks_a_push_that_ends_with_docs(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    pull_request_merge(repo, ["hostbox/app.py"])
    (repo / "README.md").write_text("docs")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "docs")
    output = tmp_path / "output"
    script = dedent(steps_of_check()[1].split("run: |\n", 1)[1])
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=repo,
        check=True,
        env={
            "GITHUB_OUTPUT": str(output),
            "PATH": "/usr/bin:/bin",
            "GITHUB_EVENT_NAME": "push",
        },
        timeout=10,
    )
    assert output.read_text() == "changed=true\n"


def test_the_install_job_runs_the_tests_marked_install():
    (job,) = [j for j in jobs_of(CHECK.read_text()) if j.startswith("  install:\n")]
    assert " tests/host " in job
    # A ready PR runs the installer even when its last push was a draft.
    assert "ready_for_review" in CHECK.read_text().split("workflow_call:", 1)[0]
    assert re.findall(r"^    if: (.*)$", job, re.MULTILINE) == [
        "${{ !github.event.pull_request.draft && "
        "(github.event_name != 'push' || inputs.release) }}"
    ]
    steps = re.split(r"^      - ", job, flags=re.MULTILINE)
    guard = "if: steps.paths.outputs.changed == 'true'"
    commands = [
        "uv sync --locked",
        "uv run pytest -q -m install --ignore=tests/journey",
        "scripts/install-job.sh",
    ]
    runs = [step.rstrip() for step in steps if "\n        run: " in step]
    paths, *rest = runs
    assert paths.startswith("id: paths\n")
    assert rest == [f"{guard}\n        run: {cmd}" for cmd in commands]

    script = (ROOT / "scripts/install-job.sh").read_text()
    assert re.search(
        r"^journey=\$\(.* token create ci-journey --json .*\)\n"
        r"HOSTBOX_JOURNEY_ADDRESS=http://127\.0\.0\.1:8817/mcp "
        r"HOSTBOX_JOURNEY_TOKEN=\$journey \\\n"
        r"    uv run pytest -q -s -m install tests/journey \|\| fail ",
        script,
        re.MULTILINE,
    )


def path_changed(repo, job):
    output = repo.parent / "output"
    output.write_text("")
    (body,) = [j for j in jobs_of(CHECK.read_text()) if j.startswith(f"  {job}:\n")]
    step = body.split("      - id: paths\n")[1].split("      - ")[0]
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", dedent(step.split("run: |\n")[1])],
        cwd=repo,
        check=True,
        timeout=10,
        env={"GITHUB_OUTPUT": str(output), "PATH": "/usr/bin:/bin"},
    )
    return output.read_text().strip()


@pytest.mark.parametrize(
    ("job", "folder"),
    [
        ("check", "tests/repo"),
        ("docker", "tests/api"),
        ("isolation", "tests/isolation"),
        ("kvm", "tests/runtime"),
        ("install", "tests/client"),
        ("bench", "hostbox/bench"),
    ],
)
def test_path_filter_follows_new_and_renamed_files(tmp_path, job, folder):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")

    def commit(message, expected="true"):
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", message)
        assert path_changed(repo, job) == f"changed={expected}", message

    notes = repo / "README.md"
    notes.write_text("first")
    commit("no parent available")
    notes.write_text("second")
    commit("docs alone", "false")
    case = repo / folder / "test_new.py"
    case.parent.mkdir(parents=True)
    case.write_text("original")
    commit("add")
    renamed = case.rename(case.with_name("test_renamed.py"))
    commit("rename")
    renamed.write_text("edited")
    commit("edit after rename")
    renamed.unlink()
    commit("delete")


@pytest.mark.parametrize(
    ("path", "jobs"),
    [
        ("tests/api/conftest.py", "docker kvm"),
        ("tests/conftest.py", "docker isolation kvm install"),
        ("tests/cli/cli_rig.py", "docker isolation kvm"),
        ("tests/conformance/docker_rig.py", "docker isolation kvm"),
        ("tests/web/test_pool_script.py", "docker kvm"),
        ("Makefile", "docker isolation kvm install bench"),
        ("pyproject.toml", "docker isolation kvm install bench"),
        ("sdk/python/pyproject.toml", "docker isolation kvm install bench"),
        ("uv.lock", "docker isolation kvm install bench"),
    ],
)
def test_shared_inputs_select_their_jobs(tmp_path, path, jobs):
    repo = tmp_path / "repo"
    repo.mkdir()
    pull_request_merge(repo, [path])
    for job in jobs.split():
        assert path_changed(repo, job) == "changed=true", job


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("scripts/snapshot-pin.sh", "check install"),
        ("scripts/release-guest.sh", "check"),
        ("hostbox/egress/proxy.py", "check docker bench isolation kvm install"),
        ("hostbox/egress/Dockerfile", "check docker bench isolation kvm install"),
        ("hostbox/dirs.py", "check docker bench"),
    ],
)
def test_indirect_inputs_select_only_affected_jobs(tmp_path, path, expected):
    repo = tmp_path / "repo"
    repo.mkdir()
    pull_request_merge(repo, [path])
    jobs = [job.split(":", 1)[0].strip() for job in jobs_of(CHECK.read_text())]
    results = {job: path_changed(repo, job) for job in jobs}
    assert set(results.values()) <= {"changed=true", "changed=false"}
    assert {job for job, result in results.items() if result == "changed=true"} == set(
        expected.split()
    )
