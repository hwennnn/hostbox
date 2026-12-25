import json
import os
import re
import shutil
import subprocess
from functools import partial
from pathlib import Path

import pytest
from test_exec_contract import listening, served

from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.errors import HttpErrorCode, OperationErrorCode
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

PACKAGE = Path(__file__).parents[1]
CODES = sorted({c.value for c in HttpErrorCode} | {c.value for c in OperationErrorCode})


def union(field: str, block: str) -> set[str]:
    said = re.search(rf'{field}: ((?:"\w+"(?: \| )?)+)', block)[1]
    return set(re.findall(r'"(\w+)"', said))


def test_the_types_admit_every_value_the_api_answers():
    declared = (PACKAGE / "src/index.d.ts").read_text()
    states = re.search(r"type MachineState =(.*?)\n\n", declared, re.S)[1]
    machine = re.search(r"interface MachineData \{(.*?)\n\}", declared, re.S)[1]
    snapshot = re.search(r"interface Snapshot \{(.*?)\n\}", declared, re.S)[1]
    assert set(re.findall(r'"(\w+)"', states)) == set(t.MachineState)
    assert union("desiredState", machine) == set(t.DesiredState)
    assert union("priority", machine) == set(t.Priority)
    assert union("idleAction", machine) == set(t.IdleAction)
    assert union("mode", machine) == set(t.EgressMode)
    assert union("state", snapshot) == set(t.SnapshotState) | {"missing"}


def node_or_skip() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not on PATH, so the TypeScript SDK's tests did not run")
    said = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    if int(said.lstrip("v").split(".")[0]) < 20:
        pytest.skip(f"node {said.strip()} is older than 20, which the SDK needs")
    return node


def test_the_typescript_sdk_against_the_real_api(tmp_path):
    node, store = node_or_skip(), Store(tmp_path / "db")
    runtime = FakeRuntime(Capabilities(True, False, False, False, 0), "sdk")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    env["HOSTBOX_TOKEN"], env["HOSTBOX_TEST_CODES"] = " hbo_t\n", json.dumps(CODES)
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        argv = [node, "--test", "--test-concurrency=1", "--test-reporter=spec"]
        env["HOSTBOX_URL"] = server.url
        ran = subprocess.run(argv, cwd=PACKAGE, env=env, capture_output=True, text=True)
    store.close()
    assert ran.returncode == 0, ran.stdout + ran.stderr
