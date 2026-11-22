import pytest

from hostbox.cli.main import main
from hostbox.client import hosts

TORN = [
    b"",
    b"\0" * 64,
    b"\xff\xfe",
    b'address = "https://devb',
    b'address = "https://devbox.example"\n',
]


@pytest.mark.parametrize("torn", TORN)
def test_a_torn_saved_host_says_its_file_and_hostbox_connect(
    tmp_path, monkeypatch, capsys, torn
):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / ".hostbox/hosts/devbox.toml"
    path.parent.mkdir(parents=True)
    path.write_bytes(torn)
    for argv in (["ls"], ["ls", "--host", "devbox"], ["hosts", "rm", "devbox"]):
        capsys.readouterr()
        assert main(argv) == 4
        err = capsys.readouterr().err
        assert "Traceback" not in err and len(err.splitlines()) == 1
        assert str(path) in err and "hostbox connect" in err
    assert main(["hosts", "ls"]) == 0
    assert "unreadable" in capsys.readouterr().out
    assert hosts.address_of("devbox") is None
