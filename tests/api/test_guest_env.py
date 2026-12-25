import json

import pytest

from hostbox.api import wire
from hostbox.api.errors import ApiError

STARTUP = [
    "BASH_ENV", "ENV", "BASHOPTS", "SHELLOPTS", "PS4", "GCONV_PATH",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
]  # fmt: skip


@pytest.mark.parametrize("name", STARTUP)
def test_a_name_that_runs_code_at_startup_is_refused_at_create(name):
    with pytest.raises(ApiError):
        wire.Create.parse(json.dumps({"env": {name: "/data/hook"}}).encode())


@pytest.mark.parametrize("name", STARTUP)
def test_a_name_that_runs_code_at_startup_is_refused_at_exec(name):
    body = {"argv": ["true"], "envs": {name: "/data/hook"}}
    with pytest.raises(ApiError):
        wire.Exec.parse(json.dumps(body).encode())


def test_a_plain_name_is_still_taken():
    assert wire.Create.parse(b'{"env": {"ENVIRONMENT": "x"}}').env


PROXY = ["HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY",
         "all_proxy", "NO_PROXY", "no_proxy"]  # fmt: skip


@pytest.mark.parametrize("name", PROXY)
@pytest.mark.parametrize("shape", [wire.Create, wire.Exec])
def test_a_name_that_picks_the_proxy_is_refused_with_its_reason(name, shape):
    field = "env" if shape is wire.Create else "envs"
    body = {"argv": ["true"]} if shape is wire.Exec else {}
    body[field] = {name: "http://wrong.invalid:9"}
    with pytest.raises(ApiError, match=f"{name} is set by hostbox"):
        shape.parse(json.dumps(body).encode())
