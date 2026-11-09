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


def test_no_required_job_sits_behind_a_workflow_path_filter():
    trigger = CHECK.read_text().split("\njobs:\n", 1)[0]
    assert steps_of_check()
    assert not re.search(r"^\s*paths(-ignore)?:", trigger, re.MULTILINE)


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


def test_the_install_job_runs_the_tests_marked_install():
    (job,) = [j for j in jobs_of(CHECK.read_text()) if j.startswith("  install:\n")]
    assert "run: uv run pytest -q -m install\n" in job
    assert " tests/host " in job
