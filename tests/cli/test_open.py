import json
import sys

import httpx
import pytest
from test_pair import Hostboxd

from hostbox.cli import connect
from hostbox.client.client import Client, HostboxError


def test_open_hands_the_page_a_code_in_the_fragment(tmp_path):
    seen, browser = tmp_path / "opened", tmp_path / "browser"
    writes = f"import sys; open({str(seen)!r}, 'w').write(sys.argv[1])"
    browser.write_text(f"#!{sys.executable}\n{writes}\n")
    browser.chmod(0o755)
    hostboxd = Hostboxd(tmp_path).start()
    try:
        opened = hostboxd("open", "--json", BROWSER=f"{browser} %s")
        assert opened.returncode == 0, opened.stderr
        page, _, given = seen.read_text().partition("#")
        assert page == f"{hostboxd.url}/" == json.loads(opened.stdout)["url"]
        assert given not in opened.stdout + opened.stderr
        own = {"Host": hostboxd.host, "Origin": f"http://{hostboxd.host}"}
        signed = httpx.post(f"{page}v1/session", json={"code": given}, headers=own)
        assert signed.status_code == 204, signed.text
    finally:
        hostboxd.halt()


def test_open_refuses_a_host_it_reaches_through_an_ssh_tunnel(monkeypatch):
    opened = []
    monkeypatch.setattr(connect.webbrowser, "open", opened.append)
    unused = httpx.MockTransport(lambda request: httpx.Response(500))
    tunneled = Client("http://127.0.0.1:8817", "hbo_t", transport=unused)
    with pytest.raises(HostboxError) as refused:
        connect.open_page(tunneled, None)
    assert refused.value.code == "bad_request" and "ssh -L" in str(refused.value)
    assert opened == []
