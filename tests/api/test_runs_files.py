import asyncio
import json
import threading
from base64 import b64encode

import httpx
import pytest
from test_runs import ended, running, runs, until
from test_start_on_boot import hostboxd

from hostbox.api import runs as batches
from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.base import ExitStatus
from hostbox.runtime.fake import COUNTER, FakeRuntime

HOME, BIG = "/data/home", "y" * 100_000


@pytest.fixture
def runtime(store):
    caps = Capabilities(True, False, False, False, 0)
    return FakeRuntime(caps, store.meta.install_id)


def page(client, id, **asked):
    return client.request("GET", f"/v1/runs/{id}", params={"output": 1, **asked})


def refused(client, **body):
    with pytest.raises(HostboxError) as said:
        runs(client, key=str(body), argv=["true"], inputs=[{}], **body)
    return said.value.error["code"]


def test_files_go_in_before_the_command_and_come_back_with_its_result(
    store, runtime, monkeypatch
):  # fmt: skip
    real, modes = batches.DELETE, []

    async def looked(request, machine):
        modes.append(dict(runtime._host.disks[machine].modes))
        return await real(request, machine)

    monkeypatch.setattr(batches, "DELETE", looked)
    with hostboxd(store, runtime) as client:
        agent = Client(client.url, client.create_token({"name": "a"})["token"])
        other = Client(client.url, client.create_token({"name": "b"})["token"])
        files = [
            {"path": f"{HOME}/in.txt", "content": "hello\n", "mode": "0600"},
            {"path": f"{HOME}/in.bin", "content": b64encode(b"\0\xff").decode(),
             "base64": True, "mode": "0755"},
            {"path": f"{HOME}/sub/big.txt", "content": BIG},
        ]  # fmt: skip
        outputs = [f"{HOME}/in.bin", f"{HOME}/sub/big.txt", f"{HOME}/gone", HOME]
        sent = runs(agent, argv=["cat", f"{HOME}/in.txt"], inputs=[{}],
                    files=files, outputs=outputs)  # fmt: skip
        (light,) = ended(agent, sent["id"])["runs"]
        assert light["state"] == "exited" and "files" not in light
        (run,) = page(agent, sent["id"])["runs"]
        assert run["stdout"] == "hello\n"
        binary, big, gone, folder = run["files"]
        assert (binary["content"], binary["base64"]) == ("AP8=", True)
        assert binary["size"] == 2
        assert (big["size"], big["truncated"], big["base64"]) == (100_000, True, False)
        assert big["content"] == BIG[: batches.KEPT] and big["error"] is None
        assert (gone["path"], gone["content"], gone["error"]["code"]) == (
            f"{HOME}/gone", None, "not_found"
        )  # fmt: skip
        assert folder["error"]["code"] == "not_a_file"
        (seen,) = modes
        assert seen[f"{HOME}/in.txt"] == 0o600 and seen[f"{HOME}/in.bin"] == 0o755
        with pytest.raises(HostboxError) as hidden:
            page(other, sent["id"])
        assert hidden.value.error["code"] == "not_found"

        made = runs(client, key="made", cmd=f"echo made > {HOME}/out", inputs=[{}],
                    outputs=[f"{HOME}/out"])  # fmt: skip
        ended(client, made["id"])
        (run,) = page(client, made["id"])["runs"]
        assert [(f["content"], f["truncated"]) for f in run["files"]] == [
            ("made\n", False)
        ]  # fmt: skip
        assert client.machines() == []


def test_files_past_their_caps_are_refused_before_anything_runs(store, runtime):
    with hostboxd(store, runtime) as client:
        one = {"path": f"{HOME}/f", "content": "x"}
        assert refused(client, files=[one] * 33) == "bad_request"
        assert refused(client, outputs=[f"{HOME}/f"] * 9) == "bad_request"
        assert refused(client, files=[one | {"path": "f"}]) == "bad_request"
        assert refused(client, outputs=["f"]) == "bad_request"
        assert refused(client, files=[one | {"base64": True, "content": "%"}]) == (
            "bad_request"
        )  # fmt: skip
        assert refused(client, files=[one | {"mode": "999"}]) == "bad_request"
        body = json.dumps({"argv": ["true"], "inputs": [{}], "files": [
            one | {"content": "x" * 2**20}
        ]}).encode()  # fmt: skip
        headers = {"Authorization": "Bearer hbo_t", "Idempotency-Key": "big",
                   "Content-Type": "application/json"}  # fmt: skip
        sent = (body[i : i + 2**16] for i in range(0, len(body), 2**16))
        answer = httpx.post(f"{client.url}/v1/runs", content=sent, headers=headers)
        said = answer.status_code, answer.json()["error"]["code"]
        assert said == (413, "too_large")
        assert client.request("GET", "/v1/machines")["machines"] == []


def test_a_page_of_output_holds_at_most_its_bytes(store, runtime, monkeypatch):
    monkeypatch.setattr(batches, "PAGE_BYTES", 2**20)
    with hostboxd(store, runtime) as client:
        files = [{"path": f"{HOME}/big", "content": BIG}]
        sent = runs(client, argv=["true"], inputs=[{}] * 6, files=files,
                    outputs=[f"{HOME}/big"] * 4)  # fmt: skip
        ended(client, sent["id"])
        first = page(client, sent["id"])["runs"]
        assert 1 <= len(first) < 6
        rest = page(client, sent["id"], after=first[-1]["index"])["runs"]
        assert rest[0]["index"] == first[-1]["index"] + 1


def test_a_cancel_starts_no_command_and_brings_back_no_file(
    store, runtime, monkeypatch
):  # fmt: skip
    write, execute, entered = batches.WRITE, batches.exec_machine, threading.Event()
    release, sent, side = threading.Event(), [], f"{HOME}/ran"

    async def held(request, machine):
        answer = await write(request, machine)
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return answer

    async def late(request, machine):  # the cancel lands as the exec begins
        entered.set()
        while not any(e.is_set() for e in request.app.state.batches.gone.values()):
            await asyncio.sleep(0.01)
        return await execute(request, machine)

    real = runtime.exec

    async def recorded(instance, spec):
        sent.append(" ".join(spec.argv))
        return await real(instance, spec)

    runtime.exec = recorded
    files = [{"path": f"{HOME}/in", "content": "x"}]
    with hostboxd(store, runtime) as client:
        for key, name, patched in (("in", "WRITE", held), ("x", "exec_machine", late)):
            monkeypatch.setattr(batches, name, patched)
            entered.clear(), release.clear()
            batch = runs(client, key=key, cmd=f"echo ran > {side}", inputs=[{}],
                         files=files, outputs=[side])  # fmt: skip
            assert entered.wait(30)
            client.request("DELETE", f"/v1/runs/{batch['id']}")
            release.set()
            ended(client, batch["id"])
            (run,) = page(client, batch["id"])["runs"]
            assert (run["state"], run["stdout"], run["files"]) == (
                "cancelled", None, None
            )  # fmt: skip
            assert not [argv for argv in sent if side in argv]
            monkeypatch.setattr(batches, "WRITE", write)

        slow = runs(client, key="slow", cmd=COUNTER, timeoutSeconds=600,
                    inputs=[{}], files=files, outputs=[f"{HOME}/in"])  # fmt: skip
        running(client)
        client.request("DELETE", f"/v1/runs/{slow['id']}")
        ended(client, slow["id"])
        (run,) = page(client, slow["id"])["runs"]
        assert (run["state"], run["files"]) == ("cancelled", None)
        assert client.machines() == []


@pytest.mark.parametrize("head", [b"81a4 100 1800000000\nx", b""])
def test_a_cancel_stops_a_stalled_read(store, runtime, head):
    killed, reading = asyncio.Event(), threading.Event()

    class Stalled:
        async def output(self):
            yield "stdout", head
            reading.set()
            await killed.wait()

        async def wait(self):
            return ExitStatus(0, None, False, False)

        async def kill(self):
            killed.set()

    real = runtime.exec

    async def execute(instance, spec):
        read = spec.argv[3:5] == ["hostbox-files", "read"]
        return Stalled() if read else await real(instance, spec)

    runtime.exec = execute
    with hostboxd(store, runtime) as client:
        batch = runs(client, argv=["true"], inputs=[{}], outputs=[f"{HOME}/out"])
        assert reading.wait(30)
        client.request("DELETE", f"/v1/runs/{batch['id']}")
        until(client, batch["id"], lambda b: b["state"] == "ended", seconds=10)
        (run,) = page(client, batch["id"])["runs"]
        assert (run["state"], run["files"]) == ("cancelled", None)
        assert killed.is_set() and client.machines() == []
