import asyncio
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from hostbox.client.client import HostboxError
from hostbox.runtime.base import BROKER, INPUT
from hostbox.runtime.fake import TIMED_OUT, _finished

PAGE = "/v1/machines/t/browser/snapshot"
ACT = "/v1/machines/t/browser/actions"


UNREAD = "host_unavailable"
LONG = b'{"url": "", "title": "", "snapshot": "' + b"x" * 2**19 + b'"}'


@pytest.mark.parametrize("code,said,refused", [
    (0, b"<html>", UNREAD), (0, b'{"url": "u", "title": 1}', UNREAD), (0, LONG, UNREAD),
    (0, b'{"url": "", "title": "", "snapshot": "", "x": 1}', UNREAD),
    (0, b'{"url": "", "title": "", "snapshot": "\\ud800"}', UNREAD),
    (0, b'{"url": "", "title": "", "snapshot": "", "tabs": [{"id": "x"}]}', UNREAD),
    (3, b"", "operation_conflict"), (5, b"", "operation_conflict"),
])  # fmt: skip
def test_hostboxd_passes_on_no_answer_of_another_shape(fake, monkeypatch, code, said,
                                                       refused):
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    real = fake.runtime.exec

    async def answers(instance, spec):
        if spec.argv[:2] == ["hostbox-desktop", "browser"]:
            return _finished(code, said)
        return await real(instance, spec)

    monkeypatch.setattr(fake.runtime, "exec", answers)
    with pytest.raises(HostboxError) as no:
        fake.client.request("GET", PAGE)
    error = no.value.error
    assert (error["code"], error["retryable"]) == (refused, False)
    assert code != 3 or "hostbox template build desktop" in error["message"]
    assert code != 5 or "close what covers it" in error["message"]


def test_typed_text_goes_on_stdin_and_into_no_line_or_answer(fake, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    real, seen = fake.runtime.exec, []

    async def spied(instance, spec):
        seen.append(spec)
        return await real(instance, spec)

    monkeypatch.setattr(fake.runtime, "exec", spied)
    for ref, refused in (("e2", None), ("e9", "operation_conflict")):
        try:
            said = fake.client.request("POST", ACT, body={
                "type": "type", "ref": ref, "text": "hunter2"})  # fmt: skip
        except HostboxError as no:
            said = no.error
        assert refused is None or said["code"] == refused
        assert "hunter2" not in str(said)
    typed = [(s.argv, s.stdin) for s in seen if "type" in s.argv]
    assert typed == [(["hostbox-desktop", "browser", "type", ref], b"hunter2")
                     for ref in ("e2", "e9")]  # fmt: skip
    assert fake.client.request("POST", ACT, body={"type": "press", "key": "Tab"})
    assert "hunter2" not in caplog.text
    went = fake.client.request("POST", ACT, body={
        "type": "navigate", "url": "https://example.test/?code=hunter2"})  # fmt: skip
    assert went == {"url": "https://example.test/?code=hunter2", "title": "",
                    "loading": True}  # fmt: skip
    assert [s.stdin for s in seen if "navigate" in s.argv] == [went["url"].encode()]
    assert [s.argv for s in seen if "navigate" in s.argv] == [
        ["hostbox-desktop", "browser", "navigate"]]
    tabs = fake.client.request("POST", ACT, body={
        "type": "tab", "tab": "t1", "action": "select"})  # fmt: skip
    assert [tab["current"] for tab in tabs["tabs"]] == [True]
    assert [(s.argv, s.stdin) for s in seen if "tab" in s.argv] == [
        (["hostbox-desktop", "browser", "tab", "select", "t1"], None)]
    for asked in ("type e1", "press Enter", "click e1", "navigate", "tab close t2"):
        assert re.match(INPUT, f"python3 -I {BROKER} ask {asked}")


@pytest.mark.parametrize("body", [
    {"type": "type", "ref": "e1"}, {"type": "type", "ref": "e1", "text": ""},
    {"type": "type", "ref": "e1", "text": "x" * 2001}, {"type": "type", "text": "x"},
    {"type": "press", "key": "ctrl+w"}, {"type": "press"},
    {"type": "press", "key": "Enter", "ref": "e1"},
    {"type": "click", "ref": "e1", "text": "x"}, {"type": "navigate"},
    {"type": "navigate", "url": "file:///etc/passwd"}, {"type": "navigate", "url": ""},
    {"type": "navigate", "url": "javascript:alert(1)"}, {"type": "navigate", "url": 1},
    {"type": "navigate", "url": "about:config"}, {"type": "navigate", "url": "//a.b"},
    {"type": "navigate", "url": "http://@"}, {"type": "navigate", "url": "https://:443/"},
    {"type": "navigate", "url": "http://u:p@a.test/"},
    {"type": "navigate", "url": "http://a.test/", "ref": "e1"},
    {"type": "navigate", "url": "https://a.test/" + "x" * 2048},
    {"type": "navigate", "url": "https://a.test/\nx"},
    {"type": "tab", "tab": "t1"}, {"type": "tab", "action": "close"},
    {"type": "tab", "tab": "e1", "action": "select"},
    {"type": "tab", "tab": "t1", "action": "open"},
    {"type": "tab", "tab": "t1", "action": "close", "ref": "e1"},
    {"type": "click", "ref": "e1", "action": "close"},
])  # fmt: skip
def test_a_browser_action_takes_only_the_fields_its_type_needs(fake, body):
    with pytest.raises(HostboxError) as no:
        fake.client.request("POST", ACT, body=body)
    assert no.value.error["code"] == "bad_request"


@pytest.mark.parametrize("body,said", [
    ({"type": "navigate", "url": "http://a"},
     b'{"url": "u", "title": "", "loading": "no"}'),
    ({"type": "tab", "tab": "t1", "action": "close"}, b'{"tabs": [{"id": "x"}]}'),
    ({"type": "tab", "tab": "t1", "action": "close"}, b'{"url": "u", "tabs": []}'),
])  # fmt: skip
def test_a_navigation_or_tab_answer_of_another_shape_is_refused(fake, monkeypatch,
                                                                body, said):
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    real = fake.runtime.exec

    async def answers(instance, spec):
        if spec.argv[:3] == ["hostbox-desktop", "browser", body["type"]]:
            return _finished(0, said)
        return await real(instance, spec)

    monkeypatch.setattr(fake.runtime, "exec", answers)
    with pytest.raises(HostboxError) as no:
        fake.client.request("POST", ACT, body=body)
    assert no.value.error["code"] == UNREAD


@pytest.mark.parametrize("how,path,body", [
    ("GET", PAGE, None),
    ("POST", "/v1/machines/t/browser/actions", {"type": "click", "ref": "e3"}),
])  # fmt: skip
def test_a_takeover_during_the_screen_check_refuses_the_browser(fake, monkeypatch, how,
                                                                path, body):
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    real, ran = fake.runtime.exec, []
    paused, release = threading.Event(), threading.Event()

    async def pauses(instance, spec):
        if spec.argv == ["hostbox-desktop", "status"] and not paused.is_set():
            paused.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        if spec.argv[:2] == ["hostbox-desktop", "browser"]:
            ran.append(spec.argv)
        return await real(instance, spec)

    def refusal():
        with pytest.raises(HostboxError) as no:
            fake.client.request(how, path, body=body)
        return no.value.error

    monkeypatch.setattr(fake.runtime, "exec", pauses)
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(refusal)
        assert paused.wait(5)
        assert fake.client.desktop("t", {"action": "takeover"})["controller"] == "human"
        release.set()
        assert call.result()["code"] == "control_held"
    assert not ran


def test_a_browser_call_after_memory_kills_says_so_and_what_to_do(fake, monkeypatch,
                                                                  caplog):
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    real = fake.runtime.exec
    told = {"snapshot": (7, b"3"), "click": (8, b"")}

    async def answers(instance, spec):
        if spec.argv[:2] == ["hostbox-desktop", "browser"]:
            return _finished(*told[spec.argv[2]], b"hostbox-browser: TimeoutError()\n")
        return await real(instance, spec)

    monkeypatch.setattr(fake.runtime, "exec", answers)
    with pytest.raises(HostboxError) as no:
        fake.client.request("GET", PAGE)
    error, mib = no.value.error, fake.client.machine("t")["spec"]["memMiB"]
    assert (error["code"], error["retryable"]) == ("operation_conflict", False)
    for said in ("killed 3 processes", "for want of memory", f"{mib} MiB",
                 "browser_tab", "memMiB"):  # fmt: skip
        assert said in error["message"], error["message"]
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("TimeoutError" in line for line in lines), lines
    assert any("for want of memory" in line and "3" in line for line in lines), lines
    with pytest.raises(HostboxError) as no:
        fake.client.request("POST", ACT, body={"type": "click", "ref": "e1"})
    error = no.value.error
    assert (error["code"], error["retryable"]) == ("operation_conflict", False)
    assert "crashed" in error["message"] and "browser_navigate" in error["message"]


def test_no_guest_stderr_puts_a_credential_in_a_line_or_an_answer(fake, monkeypatch,
                                                                    caplog):
    """A guest is not trusted to keep what it prints to itself, and holds a secret's
    value when a host echoes the header the proxy wrote: every script's stderr reaches
    hostboxd's log with no credential in a form a route takes, nor one cut short."""
    from datetime import UTC, datetime

    from hostbox.api.auth import make_session
    from hostbox.api.pair import digest

    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    now, value = datetime.now(UTC), "probe-owner-secret-DoNotLog!"
    fake.client.put_secret("KEY", {"value": value, "hosts": ["api.example.com"]})
    agent = fake.client.create_token({"name": "a", "scope": "own"})["token"]
    ticket = fake.client.request("POST", "/v1/machines/t/access",
                                 body={"purpose": "vnc"})["ticket"]  # fmt: skip
    code, cookie = state.pairing.make(now)[0], make_session("hbo_" + "o" * 43, now)
    bare = code.replace("-", "")
    forms = (code, bare, code.lower(), f"{bare[:4]} {bare[4:]}", " ".join(bare.lower()))
    assert all(digest(form) == state.pairing.live.digest for form in forms)
    held = (agent, "hbo_" + "Q" * 43, f"ticket_{ticket}", f"x{bare}x", *forms, cookie,
            value, "\\nWARNING forged')\n" + "x" * 2**16)
    printed = {"status": "hostbox-browser: Refused('" + " ".join(held),
               "stop": "Refused hba_" + "x" * (8192 - 44) + " " + ticket}
    real = fake.runtime.exec

    async def answers(instance, spec):
        if spec.argv[0] == "hostbox-desktop":
            return _finished(1, b"", printed[spec.argv[1]].encode())
        return await real(instance, spec)

    monkeypatch.setattr(fake.runtime, "exec", answers)
    caplog.set_level(logging.DEBUG)
    messages = []
    for method, path, body in (("GET", PAGE, None),
                               ("POST", "/v1/machines/t/desktop", {"action": "stop"})):
        with pytest.raises(HostboxError) as no:
            fake.client.request(method, path, body=body)
        messages.append(no.value.error["message"])
    lines = [r.getMessage() for r in caplog.records if "Refused" in r.getMessage()]
    assert {line.split(":")[0] for line in lines} == {
        "hostbox-desktop status", "hostbox-desktop stop"}, lines
    for kept in (agent, "Q" * 43, ticket[:31], *forms, cookie.rpartition(".")[2],
                 value, value[:-1]):  # fmt: skip
        assert not any(kept in s for s in (*lines, *messages, caplog.text)), kept
    assert all(len(line) < 1024 for line in lines), lines
    assert all(len(said) < 300 for said in messages), messages


def test_a_browser_that_ended_says_so_and_a_start_brings_it_back(fake, monkeypatch,
                                                                  caplog):
    """The broker ends with Chromium, killed for want of memory or closed: the call
    says the browser has ended and that desktop_start starts it again, which a start
    on the running screen does through the script's start."""
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    real, started, told = fake.runtime.exec, [], iter([(9, b"2"), (9, b"")])
    ends = iter([0, 3, 1])  # this template's start; one from before it; a failed one

    async def answers(instance, spec):
        if spec.argv[:2] == ["hostbox-desktop", "browser"]:
            return _finished(*next(told), b"hostbox-browser: Ended()\n")
        if spec.argv[0] == "hostbox-desktop" and spec.argv[1].isdigit():
            started.append(spec.argv[1:])
            return _finished(next(ends))
        return await real(instance, spec)

    monkeypatch.setattr(fake.runtime, "exec", answers)
    mib = fake.client.machine("t")["spec"]["memMiB"]
    for said in (("killed 2 processes", "for want of memory", f"{mib} MiB"), ()):
        with pytest.raises(HostboxError) as no:
            fake.client.request("GET", PAGE)
        error = no.value.error
        assert (error["code"], error["retryable"]) == ("operation_conflict", False)
        again = "desktop_start starts it again with the tabs"
        for words in ("has ended", again, *said):
            assert words in error["message"], error["message"]
        assert said or "memory" not in error["message"], error["message"]
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert sum("for want of memory" in line for line in lines) == 1, lines
    for _ in range(2):
        assert fake.client.desktop("t", {"action": "start"})["running"] is True
    with pytest.raises(HostboxError) as no:
        fake.client.desktop("t", {"action": "start"})
    assert no.value.error["code"] == "operation_conflict"
    assert started == [["1280", "800"]] * 3


@pytest.mark.parametrize("asked,retryable", [
    (("GET", PAGE, None), True),
    (("POST", ACT, {"type": "click", "ref": "e1"}), False),
])  # fmt: skip
def test_a_call_past_its_deadline_is_retryable_only_where_it_acted_on_nothing(
    fake, monkeypatch, caplog, asked, retryable
):
    """A microVM just resumed on a loaded host can take past 30 s to answer its first
    call and seconds the next; a click that ran past it may have clicked. The guest
    writes no stderr before the runtime ends it, so the log line is hostboxd's."""
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.client.desktop("t", {"action": "start"})
    real = fake.runtime.exec

    async def slow(instance, spec):
        if spec.argv[:2] == ["hostbox-desktop", "browser"]:
            process = _finished(0)
            process.status = TIMED_OUT
            return process
        return await real(instance, spec)

    monkeypatch.setattr(fake.runtime, "exec", slow)
    method, path, body = asked
    with pytest.raises(HostboxError) as no:
        fake.client.request(method, path, body=body)
    error = no.value.error
    assert (error["code"], error["retryable"]) == ("operation_conflict", retryable)
    assert "did not answer within 30 s" in error["message"]
    assert retryable or "browser_snapshot" in error["message"]
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("hostbox-desktop browser ran past its 30 s" in x for x in lines), lines
