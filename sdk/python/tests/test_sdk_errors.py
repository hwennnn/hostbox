import hostbox_sdk as sdk
import httpx
import pytest
from hostbox_sdk import errors

from hostbox.domain.errors import HttpErrorCode, OperationErrorCode

CODES = {code.value for code in HttpErrorCode} | {c.value for c in OperationErrorCode}


def test_every_code_in_the_registry_has_its_own_exception():
    assert set(errors.BY_CODE) == CODES
    assert len(set(errors.BY_CODE.values())) == len(CODES)
    for code, kind in errors.BY_CODE.items():
        assert issubclass(kind, sdk.HostboxError) and kind.code == code
        assert getattr(sdk, kind.__name__) is kind
    assert type(errors.raised({"code": "new_one"})) is sdk.HostboxError


def refused(kind, call):
    with pytest.raises(kind) as caught:
        call()
    assert (caught.value.code, caught.value.request_id[:4]) == (kind.code, "req_")
    return caught.value


def test_each_refusal_is_its_typed_exception(hb, server):
    machine = hb.create(name="t", idempotency_key="k")
    refused(sdk.NotFound, lambda: hb.get("nope"))
    refused(sdk.NameTaken, lambda: hb.create(name="t"))
    refused(sdk.BadRequest, lambda: hb.create(name="-bad"))
    refused(sdk.UnknownField, lambda: hb.create(colour="red"))
    refused(sdk.SpecNotAllowed, lambda: hb.create(mem_mib=9999))
    refused(sdk.IdempotencyConflict, lambda: hb.create(idempotency_key="k", vcpus=2))
    refused(sdk.MachineNotStopped, lambda: machine.save_snapshot("s"))
    refused(sdk.NotAFile, lambda: machine.read_file("/data/home"))
    refused(sdk.MissingParent, lambda: machine.write_file("/data/home/a/b", b""))
    refused(sdk.MachineNotRunning, lambda: machine.stop().exec("true"))
    with sdk.Hostbox(server.url, "hba_wrong") as stranger:
        refused(sdk.InvalidKey, lambda: stranger.get("t"))


def test_a_conflict_carries_the_operation_it_met(hb, server):
    machine = hb.create(name="t")
    server.app.state.converger.kick = lambda _: None
    http = httpx.Client(base_url=server.url, headers={"Authorization": "Bearer hbo_t"})
    began = http.post("/v1/machines/t/stop", headers={"Idempotency-Key": "a"}).json()
    hb.retry_seconds = 0
    error = refused(sdk.OperationConflict, machine.suspend)
    assert (error.operation_id, error.retryable) == (began["id"], True)
