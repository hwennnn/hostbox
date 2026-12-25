import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from time import sleep

import httpx
import pytest
from cli_rig import Rig

from hostbox.lock import holder

AGENT = re.compile(r"hba_[A-Za-z0-9_-]{43}")
CODE = re.compile(r"[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}")
WRONG = "0000-0000"
SMUGGLED = (
    "evil.example:8817", "127.0.0.1:8817.evil.example", "127.0.0.1",
    "127.0.0.1:8817/v1/pair?", "evil.example/v1/pair?",
)  # fmt: skip


class Hostboxd(Rig):
    lifetime = None

    def launch(self, *argv):
        launch = super().launch(*argv)
        if self.lifetime is not None:
            set_it = (
                f"import hostbox.api.pair as p\np.LIFETIME_SECONDS = {self.lifetime}"
            )
            launch[2] = f"{set_it}\n{launch[2]}"
        return launch

    def start(self):
        started = subprocess.run(
            self.launch("up", "--runtime", "fake", "--detach", "--json"),
            env=self.env(), capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        assert started.returncode == 0, started.stderr
        answer = json.loads(started.stdout)
        self.url, self.pid = answer["url"], answer["pid"]
        return self

    def halt(self):
        os.kill(self.pid, 15)
        while holder(self.home / ".hostbox/hostboxd.pid") is not None:
            sleep(0.02)

    @property
    def host(self):
        return self.url.removeprefix("http://")

    @property
    def token(self):
        return (self.home / ".hostbox/token").read_text()

    def post(self, path, *, token=None, host=None, **sent):
        headers = {"Host": host or self.host, "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return httpx.post(f"{self.url}{path}", headers=headers, **sent)

    def code(self):
        answer = self.post("/v1/admin/pair", token=self.token)
        assert answer.status_code == 200, answer.text
        return answer.json()["code"]

    def pair(self, code, **sent):
        return self.post("/v1/pair", json={"code": code}, **sent)


@pytest.fixture
def hostboxd(tmp_path):
    rig = Hostboxd(tmp_path).start()
    yield rig
    rig.halt()


def refused(answer):
    assert answer.status_code == 401, answer.text
    assert answer.json()["error"]["code"] == "invalid_ticket"
    assert "hbo_" not in answer.text
    return True


def test_code_works_once(hostboxd):
    made = hostboxd.post("/v1/admin/pair", token=hostboxd.token).json()
    assert set(made) == {"code", "expiresAt"}
    assert CODE.fullmatch(made["code"])
    expires = datetime.fromisoformat(made["expiresAt"])
    assert 590 < (expires - datetime.now(UTC)).total_seconds() <= 600
    paired = hostboxd.pair(made["code"])
    assert paired.status_code == 200, paired.text
    host = httpx.get(
        f"{hostboxd.url}/v1/host",
        headers={"Host": hostboxd.host, "Authorization": f"Bearer {hostboxd.token}"},
    ).json()
    answer = paired.json()
    assert AGENT.fullmatch(answer.pop("token"))
    assert answer == {"installId": host["installId"], "hostname": host["hostname"]}
    assert refused(hostboxd.pair(made["code"]))


def test_pairing_answers_an_agent_token(hostboxd):
    owner = {"Host": hostboxd.host, "Authorization": f"Bearer {hostboxd.token}"}
    key = owner | {"Idempotency-Key": "k"}
    made = httpx.post(f"{hostboxd.url}/v1/machines", headers=key, json={"name": "m"})
    first, second = (hostboxd.pair(hostboxd.code()).json() for _ in range(2))
    sent = {"code": hostboxd.code(), "machineId": "m"}
    pinned = hostboxd.post("/v1/pair", json=sent).json()
    values = [first["token"], second["token"], pinned["token"]]
    assert all(AGENT.fullmatch(v) for v in values) and len(set(values)) == 3
    assert hostboxd.token not in json.dumps([first, second, pinned])
    rows = httpx.get(f"{hostboxd.url}/v1/admin/tokens", headers=owner).json()
    scopes = sorted((r["scope"], r["machineId"]) for r in rows["tokens"])
    pinned_to = made.json()["machineId"]
    assert scopes == [("machine", pinned_to), ("own", None), ("own", None)]
    agent = {"Host": hostboxd.host, "Authorization": f"Bearer {first['token']}"}
    assert httpx.get(f"{hostboxd.url}/v1/machines", headers=agent).status_code == 200
    for path in ("/v1/admin/pair", "/v1/admin/tokens"):
        assert hostboxd.post(path, token=first["token"], json={}).status_code == 403
    code = hostboxd.code()
    empty = hostboxd.post("/v1/pair", json={"code": code, "machineId": ""})
    assert empty.status_code == 400 and "hba_" not in empty.text
    assert AGENT.fullmatch(hostboxd.pair(code).json()["token"])


def test_code_expires(tmp_path):
    rig = Hostboxd(tmp_path)
    rig.lifetime = 1
    rig.start()
    try:
        code = rig.code()
        sleep(1.1)
        assert refused(rig.pair(code))
    finally:
        rig.halt()


def test_five_wrong_codes_void_it(hostboxd):
    code = hostboxd.code()
    for _ in range(5):
        assert refused(hostboxd.pair(WRONG))
    assert refused(hostboxd.pair(code))


def test_four_wrong_codes_leave_it_and_a_new_code_starts_clean(hostboxd):
    hostboxd.code()
    for _ in range(4):
        assert refused(hostboxd.pair(WRONG))
    code = hostboxd.code()
    for _ in range(4):
        assert refused(hostboxd.pair(WRONG))
    assert hostboxd.pair(code).status_code == 200


def test_pair_needs_no_token_and_admin_pair_does(hostboxd):
    assert refused(hostboxd.pair(WRONG))
    bare = hostboxd.post("/v1/admin/pair")
    assert (bare.status_code, bare.json()["error"]["code"]) == (401, "missing_key")
    wrong = hostboxd.post("/v1/admin/pair", token="hbo_wrong")
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (401, "invalid_key")
    assert hostboxd.post("/v1/machines", json={}).status_code == 401
    assert hostboxd.pair(hostboxd.code()).status_code == 200


def test_making_a_code_voids_the_one_before_it(hostboxd):
    first = hostboxd.code()
    second = hostboxd.code()
    assert refused(hostboxd.pair(first))
    assert hostboxd.pair(second).status_code == 200


def test_a_restart_voids_the_code(hostboxd):
    code = hostboxd.code()
    hostboxd.halt()
    hostboxd.start()
    assert refused(hostboxd.pair(code))


def test_no_refusal_says_why(hostboxd):
    def body(answer):
        return {k: v for k, v in answer.json()["error"].items() if k != "requestId"}

    never = body(hostboxd.pair(WRONG))
    used = hostboxd.code()
    hostboxd.pair(used)
    assert body(hostboxd.pair(used)) == never
    void = hostboxd.code()
    for _ in range(5):
        assert body(hostboxd.pair(WRONG)) == never
    assert body(hostboxd.pair(void)) == never


def test_a_code_sent_many_times_at_once_works_once(hostboxd):
    code = hostboxd.code()
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(lambda _: hostboxd.pair(code), range(16)))
    assert sorted(a.status_code for a in answers) == [200] + [401] * 15


def test_guesses_sent_at_once_get_five_tries(hostboxd):
    code = hostboxd.code()
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda _: hostboxd.pair(WRONG), range(16)))
    assert refused(hostboxd.pair(code))


@pytest.mark.parametrize("guess", ["", "é", "ß" * 8, "\x00", "x" * 900])
def test_a_strange_guess_is_a_wrong_code(hostboxd, guess):
    assert refused(hostboxd.pair(guess))


def test_a_big_body_is_refused_and_spends_no_try(hostboxd):
    code = hostboxd.code()
    for _ in range(5):
        big = hostboxd.pair("x" * 100_000)
        assert (big.status_code, big.json()["error"]["code"]) == (413, "too_large")
    assert hostboxd.pair(code).status_code == 200


def test_a_guess_that_is_not_text_never_crashes(hostboxd):
    code = hostboxd.code()
    for body in (b'{"code": 7}', b'{"code": null}', b"{", b"[]", b""):
        assert hostboxd.post("/v1/pair", content=body).status_code == 400
    lone = hostboxd.post("/v1/pair", content=b'{"code": "\\ud800"}')
    assert lone.status_code in (400, 401), lone.text
    sent = hostboxd.post("/v1/pair", json={"code": WRONG, "extra": code})
    assert sent.json()["error"]["code"] == "unknown_field"
    assert code not in sent.text
    assert hostboxd.pair(code).status_code == 200


def test_a_person_may_type_it_loosely(hostboxd):
    code = hostboxd.code()
    assert hostboxd.pair(f" {code.lower().replace('-', '')}\n").status_code == 200
    swapped = hostboxd.code().replace("0", "O").replace("1", "L")
    assert hostboxd.pair(swapped).status_code == 200


def test_code_and_token_stay_out_of_the_log(hostboxd):
    code = hostboxd.code()
    hostboxd.pair(WRONG)
    hostboxd.post("/v1/pair", json={"code": code, "extra": 1})
    hostboxd.pair(code)
    hostboxd.pair(code)
    hostboxd.halt()
    log = (hostboxd.home / ".hostbox/hostboxd.log").read_text()
    assert "POST /v1/pair" in log
    assert code not in log
    assert hostboxd.token not in log
    hostboxd.start()


@pytest.mark.parametrize("host", SMUGGLED)
def test_the_host_check_comes_before_the_code(hostboxd, host):
    code = hostboxd.code()
    for _ in range(5):
        answer = hostboxd.pair(code, host=host)
        assert answer.status_code == 403
        assert answer.json()["error"]["code"] == "permission_denied"
    assert hostboxd.pair(code).status_code == 200


@pytest.mark.parametrize("host", SMUGGLED)
def test_a_host_header_cannot_borrow_the_public_route(hostboxd, host):
    answer = hostboxd.post("/v1/machines", json={"name": "t"}, host=host)
    assert answer.status_code == 403


@pytest.mark.parametrize("path", ["/v1/pair/", "//v1/pair", "/v1/pair/../machines"])
def test_only_the_exact_path_is_public(hostboxd, path):
    answer = hostboxd.post(path, json={"code": WRONG})
    assert answer.json()["error"]["code"] in ("missing_key", "not_found")


def test_the_answer_sends_no_cors_headers(hostboxd):
    code = hostboxd.code()
    origin = {"Origin": "https://evil.example", "Host": hostboxd.host}
    answer = httpx.post(f"{hostboxd.url}/v1/pair", json={"code": code}, headers=origin)
    assert not [name for name in answer.headers if name.startswith("access-control")]


def test_only_a_hash_is_kept_and_codes_are_random():
    from hostbox.api.pair import ALPHABET, Pairing

    now = datetime.now(UTC)
    pairing = Pairing()
    codes = [pairing.make(now)[0] for _ in range(500)]
    assert len(set(codes)) == 500
    assert set("".join(codes)) - {"-"} == set(ALPHABET)
    assert len(ALPHABET) == 32
    kept = repr(vars(pairing))
    assert codes[-1] not in kept and codes[-1].replace("-", "") not in kept
