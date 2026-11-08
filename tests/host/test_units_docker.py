import subprocess
from pathlib import Path

import pytest

from hostbox.host.plan import SharedKernel, VirtualMachine, size_pool
from hostbox.host.units import render_units

pytestmark = pytest.mark.docker

IMAGE = "hostbox-test-units"
DOCKERFILE = """\
FROM debian:trixie-slim
LABEL hostbox.test=units
RUN apt-get update && apt-get install -y --no-install-recommends systemd nftables
RUN ln -s /bin/true /usr/local/bin/hostbox
"""
CHECK = """\
cp -r /files/etc/. /etc/
nft -c -f /etc/hostbox/firewall.nft
systemd-analyze verify hostboxd.service hostbox.slice
"""


SYSTEMD_IMAGE = "hostbox-test-units-systemd"
SYSTEMD_DOCKERFILE = """\
FROM debian:trixie-slim
LABEL hostbox.test=units
RUN apt-get update && apt-get install -y --no-install-recommends \\
    ca-certificates curl nftables python3 python3-venv systemd systemd-sysv
COPY *.whl /tmp/
RUN python3 -m venv /opt/hostbox && /opt/hostbox/bin/pip install -q /tmp/*.whl
RUN ln -s /opt/hostbox/bin/hostbox /usr/local/bin/hostbox
CMD ["/sbin/init"]
"""
START = """\
for try in $(seq 600); do
    systemctl is-system-running --wait | grep -Eqx 'running|degraded' && break
    sleep 0.1
done
cp -r /files/etc/. /etc/
sed -i 's/runtime = "docker"/runtime = "fake"/' /etc/hostbox/config.toml
printf 'hbo_%043d' 0 > /etc/hostbox/token
chmod 0640 /etc/hostbox/token
chmod 0750 /etc/hostbox
mkdir -p /var/lib/hostbox
systemctl daemon-reload
systemctl start hostboxd
for try in $(seq 50); do
    curl -fs -H 'Host: 127.0.0.1:8817' http://127.0.0.1:8817/healthz && exit 0
    sleep 0.2
done
journalctl -u hostboxd --no-pager >&2
exit 1
"""
ROOT = "env -i PATH=$PATH hostbox status"
STRANGER = "runuser -u nobody -- env -i PATH=$PATH hostbox ls"
GROUP_USER = """\
groupadd -f hostbox
useradd -G hostbox member
chgrp hostbox /etc/hostbox /etc/hostbox/token
runuser -u member -- env -i PATH=$PATH hostbox ls
runuser -u member -- env -i PATH=$PATH hostbox down
"""
CRASH = """\
kill -9 $(cat /run/hostbox/hostboxd.pid)
sleep 4
systemctl is-active hostboxd
"""
DOWN = """\
env -i PATH=$PATH hostbox down
sleep 4
systemctl is-active hostboxd
"""


def in_container(container, script):
    return subprocess.run(
        ["docker", "exec", container, "sh", "-c", script],
        capture_output=True, text=True,
    )  # fmt: skip


def written(wall, root):
    pool = size_pool(16384, 15300, 8, 200, overhead_mib=5)
    for path, text in render_units(pool, wall).items():
        target = root / Path(path).relative_to("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return root


@pytest.fixture(scope="module")
def image():
    build = ["docker", "build", "-q", "-t", IMAGE, "-"]
    subprocess.run(build, input=DOCKERFILE, text=True, check=True, capture_output=True)
    yield IMAGE
    subprocess.run(["docker", "image", "rm", IMAGE], check=True, capture_output=True)


@pytest.mark.parametrize("wall", [SharedKernel("a", "b"), VirtualMachine()])
def test_systemd_and_nft_accept_the_rendered_files(image, tmp_path, wall):
    run = ["docker", "run", "--rm", "--label", "hostbox.test=units"]
    run += ["--cap-add", "NET_ADMIN", "-v", f"{written(wall, tmp_path)}:/files:ro"]
    checked = subprocess.run(
        [*run, image, "sh", "-ec", CHECK], capture_output=True, text=True
    )
    assert (checked.returncode, checked.stderr) == (0, "")


@pytest.fixture
def systemd(tmp_path):
    wheel = tmp_path / "wheel"
    build = ["uv", "build", "--wheel", "-q", "-o", str(wheel)]
    subprocess.run(build, check=True, capture_output=True)
    (wheel / "Dockerfile").write_text(SYSTEMD_DOCKERFILE)
    image = ["docker", "build", "-q", "-t", SYSTEMD_IMAGE, str(wheel)]
    subprocess.run(image, check=True, capture_output=True)
    files = written(SharedKernel("a", "b"), tmp_path / "files")
    boot = ["docker", "run", "-d", "--label", "hostbox.test=units", "--privileged"]
    boot += ["--cgroupns=private", "--tmpfs", "/run", "--tmpfs", "/run/lock"]
    boot += ["-v", f"{files}:/files:ro", SYSTEMD_IMAGE]
    booted = subprocess.run(boot, check=True, capture_output=True, text=True)
    container = booted.stdout.strip()
    yield container
    subprocess.run(["docker", "rm", "-f", container], check=True, capture_output=True)
    subprocess.run(
        ["docker", "image", "rm", SYSTEMD_IMAGE], check=True, capture_output=True
    )


def test_systemd_starts_hostboxd_from_the_rendered_unit(systemd):
    started = in_container(systemd, START)
    assert started.returncode == 0, started.stderr
    assert '"status":"ok"' in started.stdout


def test_the_cli_on_a_host_finds_hostboxd_with_no_variables_set(systemd):
    assert in_container(systemd, START).returncode == 0
    root = in_container(systemd, ROOT)
    assert root.returncode == 0, root.stderr
    refused = in_container(systemd, STRANGER)
    assert refused.returncode == 3, refused.stderr
    assert "cannot read /etc/hostbox/token" in refused.stderr
    assert "Traceback" not in refused.stderr
    member = in_container(systemd, GROUP_USER)
    assert member.returncode == 3, member.stderr
    assert "no access to /run/hostbox/hostboxd.pid" in member.stderr
    assert "sudo" in member.stderr
    crashed = in_container(systemd, CRASH)
    assert crashed.stdout.split()[-1] == "active", crashed.stdout
    stopped = in_container(systemd, DOWN)
    assert "hostboxd stopped" in stopped.stdout, stopped.stderr
    assert stopped.stdout.split()[-1] == "inactive", stopped.stdout
