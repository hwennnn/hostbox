import httpx
import pytest
from cli_rig import Rig
from mcp_agent import Agent
from test_pair import Hostboxd

HEADERS = (
    {"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": ""},
    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
)  # fmt: skip
ALLOWED = ({"Sec-Fetch-Site": "none"}, {"Sec-Fetch-Site": "same-origin"})


@pytest.fixture
def hostboxd(tmp_path):
    rig = Hostboxd(tmp_path).start()
    yield rig
    rig.halt()


@pytest.fixture
def rig(tmp_path):
    started = Rig(tmp_path).up()
    yield started
    started.stop()


def send(hostboxd, method, path, headers=None, **sent):
    asked = {"Host": hostboxd.host, "Authorization": f"Bearer {hostboxd.token}"}
    return httpx.request(
        method, f"{hostboxd.url}{path}", headers=asked | (headers or {}), **sent
    )


def post_from_a_page(hostboxd, headers, body):
    sent = {"Host": hostboxd.host} | headers
    return httpx.post(f"{hostboxd.url}/v1/pair", headers=sent, content=body)


def denied(answer, words):
    assert answer.status_code == 403, answer.text
    error = answer.json()["error"]
    assert error["code"] == "permission_denied"
    assert words in error["message"]


@pytest.mark.parametrize("headers", HEADERS)
@pytest.mark.parametrize("path", ["/healthz", "/v1/host"])
def test_a_request_with_an_origin_is_refused(hostboxd, path, headers):
    denied(send(hostboxd, "GET", path, headers), next(iter(headers)))


def test_a_loopback_name_on_a_port_it_does_not_serve_is_refused(hostboxd):
    port = int(hostboxd.host.rpartition(":")[2])
    assert port != 8817
    for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
        assert send(hostboxd, "GET", "/v1/host", {"Host": host}).status_code == 200
    for host in ("127.0.0.1:8817", "localhost:8817", f"127.0.0.1:{port + 1}"):
        denied(send(hostboxd, "GET", "/v1/host", {"Host": host}), "is not allowed")


def test_the_page_origin_is_the_served_port_under_http(hostboxd):
    own = {"Origin": f"http://{hostboxd.host}"}
    assert send(hostboxd, "GET", "/v1/host", own).status_code == 200
    for origin in ("http://127.0.0.1:8817", f"https://{hostboxd.host}"):
        denied(send(hostboxd, "GET", "/v1/host", {"Origin": origin}), "Origin")


@pytest.mark.parametrize("headers", ALLOWED)
def test_a_fetch_the_browser_did_not_start_from_a_page_passes(hostboxd, headers):
    assert send(hostboxd, "GET", "/v1/host", headers).status_code == 200


def test_a_cross_site_post_does_not_spend_a_pairing_try(hostboxd):
    code = hostboxd.code()
    for _ in range(5):
        sent = {"Origin": "https://evil.example", "Content-Type": "text/plain"}
        denied(post_from_a_page(hostboxd, sent, b'{"code": "0000-0000"}'), "Origin")
    assert hostboxd.pair(code).status_code == 200


@pytest.mark.parametrize(
    "kind", ["text/plain", "application/x-www-form-urlencoded", None, "json"]
)
def test_a_text_plain_body_is_refused(hostboxd, kind):
    headers = {"Content-Type": kind} if kind else {}
    body = b'{"name": "planted"}'
    answer = send(hostboxd, "POST", "/v1/machines", headers, content=body)
    denied(answer, "Content-Type")
    assert send(hostboxd, "GET", "/v1/machines").json()["machines"] == []


def test_a_chunked_text_plain_body_is_refused(hostboxd):
    answer = send(
        hostboxd, "POST", "/v1/machines", {"Content-Type": "text/plain"},
        content=iter([b'{"name": "planted"}']),
    )  # fmt: skip
    denied(answer, "Content-Type")


def test_a_json_type_with_a_charset_passes(hostboxd):
    code = hostboxd.code()
    sent = {"Content-Type": "Application/JSON; charset=utf-8"}
    body = f'{{"code": "{code}"}}'.encode()
    assert post_from_a_page(hostboxd, sent, body).status_code == 200


def test_a_post_with_no_body_needs_no_type(hostboxd):
    assert send(hostboxd, "POST", "/v1/admin/pair").status_code == 200


def test_only_the_file_upload_takes_other_bytes(hostboxd):
    keyed = {"Idempotency-Key": "a"}
    made = send(hostboxd, "POST", "/v1/machines", keyed, json={"name": "t"}).json()
    send(hostboxd, "GET", f"/v1/operations/{made['id']}?wait=25s", timeout=30)
    files = f"/v1/machines/{made['machineId']}/files"
    bare, asked = {"Content-Type": "text/plain"}, {"path": "/data/home/a"}
    answer = send(hostboxd, "PUT", files, bare, content=b"x", params=asked)
    assert answer.status_code == 201, answer.text
    denied(send(hostboxd, "POST", files, bare, content=b"x"), "Content-Type")
    sent = bare | {"Origin": "https://evil.example"}
    denied(send(hostboxd, "PUT", files, sent, content=b"x"), "Origin")


def test_the_cli_and_mcp_clients_still_pass(rig):
    for argv in (
        ("create", "--name", "by-cli"), ("exec", "by-cli", "--", "true"),
        ("ls",), ("stop", "by-cli"), ("start", "by-cli"),
    ):  # fmt: skip
        done = rig(*argv)
        assert done.returncode == 0, (argv, done.stderr)
    agent = Agent(rig.env())
    agent.tool("create_machine", name="by-mcp", deleteAfterSeconds=3600)
    agent.tool("update_machine", machine="by-mcp", metadata={"k": "v"})
    agent.tool("write_file", machine="by-mcp", path="/data/home/w", content="x")
    read = agent.tool("read_file", machine="by-mcp", path="/data/home/w")
    assert read["guestOutput"]["content"]
    agent.tool("hold_lease", machine="by-mcp", lease="work")
    agent.tool("exec", machine="by-mcp", cmd="true")
    agent.tool("stop_machine", machine="by-mcp")
    agent.tool("delete_machine", machine="by-mcp", confirm="by-mcp")
    agent.close()
