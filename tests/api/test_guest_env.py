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
