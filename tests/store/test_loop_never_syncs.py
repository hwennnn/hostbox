"""The event loop never calls fsync, fdatasync or sync_file_range and never commits,
and the store's writer thread syncs only inside a commit that restarts the WAL,
which syncs its header, through creates, execs, deletes, and many checkpoints, on a
runtime that keeps its state in files: an interposed libc records the thread of
every call the process makes, and each commit records whether it restarted the
WAL."""

import json
import os
import shutil
import subprocess
import sys
from collections import Counter

import pytest

SHIM = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
static void note(const char *what) {
    const char *log = getenv("SYNC_LOG");
    int out = log ? open(log, O_WRONLY | O_APPEND | O_CREAT, 0600) : -1;
    if (out < 0) return;
    char line[64];
    unsigned long self = (unsigned long)pthread_self();
    int n = snprintf(line, sizeof line, "%lu %s\n", self, what);
    write(out, line, n);
    close(out);
}
#ifdef __APPLE__
static int noted(int fd) { note("fsync"); return fsync(fd); }
__attribute__((used, section("__DATA,__interpose")))
static struct { const void *by, *of; } swaps[] = {{(void *)noted, (void *)fsync}};
#else
int fsync(int fd) {
    note("fsync");
    return ((int (*)(int))dlsym(RTLD_NEXT, "fsync"))(fd);
}
int fdatasync(int fd) {
    note("fdatasync");
    return ((int (*)(int))dlsym(RTLD_NEXT, "fdatasync"))(fd);
}
int sync_file_range(int fd, off_t at, off_t n, unsigned int how) {
    note("sync_file_range");
    return ((int (*)(int, off_t, off_t, unsigned int))dlsym(
        RTLD_NEXT, "sync_file_range"))(fd, at, n, how);
}
#endif
"""

CHILD = r"""
import json, os, sys, threading
from contextlib import contextmanager
from uuid import uuid4
from fastapi.testclient import TestClient
import hostbox.engine.reaper as reaper
import hostbox.store.store as store_module
from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

reaper.TICK_SECONDS = 3600
store_module.CHECKPOINT_WRITES = 3

class Watched(Store):
    def _salt(self):
        with open(self._wal, "rb") as wal:
            return wal.read(24)[16:]

    @contextmanager
    def _atomically(self, conn):
        salt = self._salt()
        with super()._atomically(conn) as tx:
            yield tx
        with open(os.environ["SYNC_LOG"], "a") as log:
            print(threading.get_ident(), "commit", int(self._salt() != salt), file=log)

from pathlib import Path
store = Watched(Path(sys.argv[1]))
base = Template(id="base", version="1", digest="sha256:b", desktop=False,
                min_mem_mib=256)
runtime = FakeRuntime(Capabilities(False, False, False, False, 0),
                      store.meta.install_id, templates=(base,),
                      state_dir=Path(sys.argv[1]).parent / "fake")
budget = Budget(max_instances=4, mem_budget_mib=2048, vcpu_budget=4)
app = create_app(store, runtime, Host(budget=budget), "hbo_t")
auth = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
with TestClient(app, headers=auth, client=("127.0.0.1", 1)) as client:
    loop = client.portal.call(threading.get_ident)
    for n in range(8):
        key = {"Idempotency-Key": uuid4().hex}
        made = client.post("/v1/machines", json={"name": f"m{n}"}, headers=key)
        id = made.json()["machineId"]
        client.portal.call(app.state.converger.settle)
        ran = client.post(f"/v1/machines/{id}/exec", json={"argv": ["true"]})
        assert ran.json()["exitCode"] == 0
        gone = {"Idempotency-Key": uuid4().hex, "X-Confirm-Delete": f"m{n}"}
        client.delete(f"/v1/machines/{id}", headers=gone)
        client.portal.call(app.state.converger.settle)
named = lambda name: [t.ident for t in threading.enumerate() if t.name.startswith(name)]
syncer, writer = named("hostbox-sync"), named("hostbox-write")
state = named("hostbox-state")
store.close()
print(json.dumps({"loop": loop, "syncer": syncer, "writer": writer, "state": state}))
"""


def test_the_event_loop_never_syncs(tmp_path):
    if not (cc := shutil.which("cc")):
        pytest.skip("no C compiler to build the interposed fsync")
    shim, log, source = tmp_path / "shim.so", tmp_path / "syncs", tmp_path / "shim.c"
    source.write_text(SHIM)
    subprocess.run([cc, "-shared", "-fPIC", "-o", shim, source], check=True)
    preload = "DYLD_INSERT_LIBRARIES" if sys.platform == "darwin" else "LD_PRELOAD"
    env = os.environ | {preload: str(shim), "SYNC_LOG": str(log)}
    ran = subprocess.run(
        [sys.executable, "-c", CHILD, tmp_path / "db"],
        env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr
    seen = json.loads(ran.stdout.splitlines()[-1])
    lines = [line.split() for line in log.read_text().splitlines()]
    calls = Counter(int(id) for id, what, *_ in lines if what != "commit")
    wrote = [line for line in lines if int(line[0]) in seen["writer"]]
    assert ["commit", "0"] in [line[1:] for line in wrote]  # Writes left the loop.
    assert sum(line[1:] == ["commit", "1"] for line in lines) >= 2
    for thread in seen["writer"]:
        mine = [line[1:] for line in lines if int(line[0]) == thread]
        # Each sync is inside the commit that next ends on its thread, a restart.
        ends = [n for n, line in enumerate(mine) if line[0] == "commit"]
        for n, line in enumerate(mine):
            within = next((mine[end] for end in ends if end > n), None)
            assert line[0] == "commit" or within == ["commit", "1"], mine
    assert not [line for line in lines if int(line[0]) == seen["loop"]], calls
    assert sum(calls[id] for id in seen["syncer"]) > 0, calls
    assert sum(calls[id] for id in seen["state"]) > 0, calls
