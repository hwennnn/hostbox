import asyncio
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from hostbox.client.client import HostboxError
from hostbox.runtime.base import BROKER, INPUT
from hostbox.runtime.fake import _finished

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
