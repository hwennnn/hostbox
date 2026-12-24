"""Build the proxy image and configure isolated Docker networks."""

import hashlib
import io
import ipaddress
import json
import re
import subprocess
import tarfile
from pathlib import Path

NAME = IMAGE = "hostbox-egress"
CONTROL = ["python3", "-m", "hostbox.egress"]
COUNTS = [*CONTROL, "counts"]
IMAGE_LABELS = '{"hostbox.egress": "image"}'
HERE = Path(__file__).parent
PORT = 3128
SUBNETS = ipaddress.ip_network("10.201.0.0/16")
HOSTS = "hostbox.egress_hosts"
HOSTS_MOST = 2**16  # of a template's hosts as JSON, what a Firecracker host reads
HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
SECRETS = "hostbox.secrets"
BRIDGE = "com.docker.network.bridge.name"
DENY_DNS = ["ip", "route", "replace", "prohibit", "127.0.0.11/32", "table", "local"]


def named(host: object) -> bool:
    """A host as a create takes it: lower case, exact, no wildcard."""
    return isinstance(host, str) and len(host) <= 253 and bool(HOSTNAME.fullmatch(host))


def listed(said: str | bytes) -> tuple[str, ...] | None:
    """A template's hosts from its label `hostbox.egress_hosts`, each once, as a create
    keeps them, or None where that is not a JSON array of names, and the image is not
    a template."""
    try:
        hosts = json.loads(said)
    except ValueError:
        return None
    if not isinstance(hosts, list) or not all(named(x) for x in hosts):
        return None
    return tuple(dict.fromkeys(hosts))


def files(here: Path = HERE) -> list[Path]:
    return sorted([*here.glob("*.py"), here / "Dockerfile"])


def build(tag: str = IMAGE) -> str:
    argv = ["docker", "build", "-q", "-t", tag, "--label", "hostbox.egress=image"]
    built = subprocess.run(
        [*argv, str(HERE)], check=True, capture_output=True, text=True
    )
    return built.stdout.strip()


def context() -> bytes:
    """The build context, from the installed package: the proxy and its Dockerfile."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for path in files():
            tar.add(path, path.name)
    return out.getvalue()


def base(here: Path = HERE) -> str:
    """The image the Dockerfile builds on, pinned by its digest."""
    file = (here / "Dockerfile").read_text()
    return re.match(r"FROM (\S+@sha256:[0-9a-f]{64})\n", file)[1]


def tag(here: Path = HERE) -> str:
    digest = hashlib.sha256(b"".join(path.read_bytes() for path in files(here)))
    return f"{IMAGE}:{digest.hexdigest()[:12]}"


def addresses(index: int) -> tuple[str, str, str, str]:
    """A machine's /29: the subnet, its gateway, the proxy at .2, the guest at .3."""
    subnet = ipaddress.ip_network((int(SUBNETS.network_address) + 8 * index, 29))
    return str(subnet), *(str(subnet[n]) for n in (1, 2, 3))


def index_of(subnet: str) -> int | None:
    found = ipaddress.ip_network(subnet, strict=False)
    if found.version != 4 or not found.overlaps(SUBNETS):
        return None
    return (int(found.network_address) - int(SUBNETS.network_address)) // 8


def covered(subnet: str) -> range:
    """Every machine /29 a network's subnet overlaps, whatever its size."""
    found = ipaddress.ip_network(subnet, strict=False)
    if found.version != 4 or not found.overlaps(SUBNETS):
        return range(0)
    start = int(SUBNETS.network_address)
    first = max(int(found.network_address), start) - start
    last = min(int(found.broadcast_address), int(SUBNETS.broadcast_address)) - start
    return range(first // 8, last // 8 + 1)


def free_index(networks: list[dict]) -> int | None:
    configs = [c for n in networks for c in (n["IPAM"]["Config"] or [])]
    taken = {i for c in configs if c.get("Subnet") for i in covered(c["Subnet"])}
    free = (i for i in range(SUBNETS.num_addresses // 8) if i not in taken)
    return next(free, None)


def network_body(name: str, index: int, labels: dict[str, str]) -> dict:
    subnet, gateway, _, _ = addresses(index)
    return {
        "Name": name, "Internal": True, "Labels": labels,
        "IPAM": {"Config": [{"Subnet": subnet, "Gateway": gateway}]},
        "Options": {
            "com.docker.network.bridge.inhibit_ipv4": "true",
            BRIDGE: f"hostbox-{index:x}",
        },
    }  # fmt: skip


def out_body(install_id: str) -> dict:
    """The proxy's one route out. Its bridge carries the guests' prefix, so the
    firewall table holds the proxy to the same rules."""
    short = hashlib.sha256(install_id.encode()).hexdigest()[:6]
    labels = {"hostbox.install": install_id, "hostbox.egress": "out"}
    return {"Name": f"{NAME}-{install_id}", "Labels": labels,
            "Options": {BRIDGE: f"hostbox-o{short}"}}  # fmt: skip


def create_body(
    install_id: str, image: str, network: str | None = None, user: str = "65534:65534"
) -> dict:
    run = "rw,nosuid,nodev,noexec,size=1m,mode=1777"
    joined = {"NetworkMode": network} if network else {}
    return {
        "Image": image, "User": user, "OpenStdin": True,
        "Labels": {"hostbox.install": install_id, "hostbox.egress": "proxy"},
        "HostConfig": {
            "CapDrop": ["ALL"], "ReadonlyRootfs": True, "Tmpfs": {"/run": run},
            "SecurityOpt": ["no-new-privileges"], "PortBindings": {},
            "PublishAllPorts": False, "RestartPolicy": {"Name": "unless-stopped"},
            **joined,
        },
    }  # fmt: skip


def deny_dns_body(image: str, guest: str, install_id: str) -> dict:
    """A helper in the guest's network namespace takes away the engine's resolver,
    which answers at 127.0.0.11 on every network but the default one."""
    return {
        "Image": image, "User": "0", "Cmd": DENY_DNS,
        "Labels": {"hostbox.helper": install_id},
        "HostConfig": {
            "NetworkMode": f"container:{guest}", "CapDrop": ["ALL"],
            "CapAdd": ["NET_ADMIN"], "ReadonlyRootfs": True,
            "SecurityOpt": ["no-new-privileges"],
        },
    }  # fmt: skip


def placed(network: dict) -> tuple[str, str]:
    """The proxy's and the guest's addresses on a machine network."""
    return addresses(index_of(network["IPAM"]["Config"][0]["Subnet"]))[2:]


def granted(chosen: dict[str, str], grant) -> dict:
    """A machine's secrets, by name and placeholder, as the proxy takes them. `grant`
    gives a secret's hosts, header, and the header's value, or None for one gone."""
    found = [{"placeholder": p} | g for name, p in chosen.items() if (g := grant(name))]
    return {"secrets": found} if found else {}


def hosts_of(labels: dict, allowed: dict) -> list[str]:
    """`allowed` holds each machine's hosts as they are now. One it lacks keeps the
    hosts its network was made with."""
    now = allowed.get(labels["hostbox.machine"])
    return json.loads(labels[HOSTS]) if now is None else now


def policy(networks: list[dict], grant=lambda name: None, allowed=None) -> list[dict]:
    allowed = allowed or {}
    return [
        dict(zip(("local", "peer"), placed(network), strict=True))
        | {"machine": labels["hostbox.machine"], "hosts": hosts_of(labels, allowed)}
        | granted(json.loads(labels.get(SECRETS, "{}")), grant)
        for network in networks
        for labels in [network["Labels"]]
    ]


def asked(sent: bytes, tag: str) -> bytes:
    """A policy as one line on the proxy's stdin, after a line break that ends any
    line a send cut short left there."""
    given = json.loads(sent)
    given = given if isinstance(given, dict) else {"policy": given}
    return b"\n" + json.dumps(given | {"id": tag}).encode() + b"\n"
