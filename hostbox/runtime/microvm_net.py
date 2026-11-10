"""A microVM's one route: a tap in its own namespace, wired by a veth pair to the
install's proxy namespace and to nothing else."""

import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from hostbox.egress.docker import HERE, PORT, SUBNETS, addresses, granted
from hostbox.runtime import base

TAP, PEER, OUT = "tap0", "veth0", "out"
HOST_LINKS = Path("/sys/class/net")
PREFIX = 29
PROXY_UID = 65534
GUESTS = range(SUBNETS.num_addresses // 16)
ROUTES_OUT = range(SUBNETS.num_addresses // 8 - 1, len(GUESTS) - 1, -1)
TABLE = """\
table inet hostbox {{}}
delete table inet hostbox
table inet hostbox {{
    chain prerouting {{
        type filter hook prerouting priority raw; policy accept;
        fib saddr . iif oif missing drop
    }}
    chain input {{
        type filter hook input priority filter; policy drop;
        iifname "lo" accept
        ct state established,related accept
        iifname "hb*" tcp dport {port} accept
    }}
    chain forward {{
        type filter hook forward priority filter; policy drop;
    }}
    chain output {{
        type filter hook output priority filter; policy drop;
        oifname "lo" accept
        ct state established,related accept
        oifname "{out}" meta skuid {uid} accept
    }}
}}
"""
TABLE_VALUES = {"port": PORT, "out": OUT, "uid": PROXY_UID}
NAT = """\
table ip {name} {{}}
delete table ip {name}
table ip {name} {{
    chain postrouting {{
        type nat hook postrouting priority srcnat; policy accept;
        iifname "{link}" oifname != "{link}" masquerade
    }}
}}
"""
FORWARDING = Path("/proc/sys/net/ipv4/ip_forward")
DOCKER_CHAIN = "DOCKER-USER"
RESOLV, UPSTREAM = Path("/etc/resolv.conf"), Path("/run/systemd/resolve/resolv.conf")
PYTHON, ASK_SECONDS = sys.executable, 10
LOADER = """\
import ctypes, json, sys, types
PR_SET_DUMPABLE = 4
if sys.platform == "linux" and ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0):
    raise SystemExit("the proxy stayed dumpable")
for name in ("hostbox", "hostbox.egress"):
    sys.modules[name] = types.ModuleType(name)
    sys.modules[name].__path__ = []
for name, source in json.load(sys.stdin).items():
    module = sys.modules[f"hostbox.egress.{name}"] = types.ModuleType(name)
    module.__package__ = "hostbox.egress"
    exec(compile(source, f"hostbox/egress/{name}.py", "exec"), module.__dict__)
sys.modules["hostbox.egress.control"].main(sys.argv[1:])
"""
PRIVATE_TMP = f"nosuid,nodev,noexec,mode=0700,uid={PROXY_UID},gid={PROXY_UID},size=4m"
BIND_RESOLVER = (
    f'mount --bind "$0" /etc/resolv.conf && mount -t tmpfs -o {PRIVATE_TMP} tmpfs /tmp '
    '&& exec "$@"'
)


def proxy_netns(install_id: str) -> str:
    return f"hostbox-egress-{install_id}"


def machine_netns(uid: int) -> str:
    return f"hostbox-{uid}"


def proxy_end(uid: int) -> str:
    return f"hb{uid}"


def out_link(install_id: str) -> str:
    return f"hostbox-p{hashlib.sha256(install_id.encode()).hexdigest()[:6]}"


def marker(install_id: str) -> str:
    return f"hostbox:{install_id}"


def owns(install_id: str) -> bool:
    """A host link's name is a short hash another install can share, so only the
    marker the link carries says it is this install's."""
    try:
        alias = (HOST_LINKS / out_link(install_id) / "ifalias").read_text()
    except OSError:
        return False
    return alias.strip() == marker(install_id)


def boot_arg(index: int) -> str:
    mask = ipaddress.ip_network(f"0.0.0.0/{PREFIX}").netmask
    return f"ip={addresses(index)[3]}:::{mask}::eth0:off"


def proxy_env(index: int) -> dict[str, str]:
    return dict.fromkeys(base.PROXY_SET, f"http://{addresses(index)[2]}:{PORT}")


def route_out(held: list[str]) -> int:
    """The highest /29 that no address on the host overlaps."""
    taken = [ipaddress.ip_interface(address).network for address in held]
    for index in ROUTES_OUT:
        subnet = ipaddress.ip_network(addresses(index)[0])
        if not any(subnet.overlaps(network) for network in taken):
            return index
    raise base.RuntimeUnavailable("no /29 is free for the proxy's route out")


def host_addresses() -> list[str]:
    said = subprocess.run(
        ["ip", "-j", "-4", "addr", "show"], capture_output=True, text=True, check=True
    )
    links = json.loads(said.stdout)
    held = (a for link in links for a in link.get("addr_info", []))
    return [f"{a['local']}/{a['prefixlen']}" for a in held]


def made_proxy(install_id: str, index: int) -> list[list[str]]:
    """The host end gets its marker in the proxy namespace and only then moves to
    this one, so a name another install holds fails the move and touches nothing."""
    proxy, link = proxy_netns(install_id), out_link(install_id)
    _, host, own, _ = addresses(index)
    home = f"/proc/{os.getpid()}/ns/net"
    return [
        ["ip", "netns", "add", proxy],
        ["ip", "-n", proxy, "link", "add", link, "type", "veth", "peer", "name", OUT],
        ["ip", "-n", proxy, "link", "set", link, "alias", marker(install_id)],
        ["ip", "-n", proxy, "link", "set", link, "netns", home],
        ["ip", "addr", "add", f"{host}/{PREFIX}", "dev", link],
        ["ip", "link", "set", link, "up"],
        ["ip", "-n", proxy, "addr", "add", f"{own}/{PREFIX}", "dev", OUT],
        ["ip", "-n", proxy, "link", "set", OUT, "up"],
        ["ip", "-n", proxy, "link", "set", "lo", "up"],
        ["ip", "-n", proxy, "route", "add", "default", "via", host],
    ]  # fmt: skip


def joined(install_id: str, uid: int, index: int) -> list[list[str]]:
    """The tap and the veth are wired to each other in the machine's namespace, which
    holds no address and forwards nothing."""
    proxy, machine, end = proxy_netns(install_id), machine_netns(uid), proxy_end(uid)
    owner = str(uid)
    steps = [
        ["ip", "-n", machine, "tuntap", "add", TAP, "mode", "tap",
         "user", owner, "group", owner],
        ["ip", "-n", machine, "link", "add", PEER, "type", "veth",
         "peer", "name", end, "netns", proxy],
        ["ip", "-n", proxy, "addr", "add", f"{addresses(index)[2]}/{PREFIX}",
         "dev", end],
        ["ip", "-n", proxy, "link", "set", end, "up"],
    ]  # fmt: skip
    for one, other in ((TAP, PEER), (PEER, TAP)):
        steps += [
            ["ip", "-n", machine, "link", "set", one, "up"],
            ["tc", "-n", machine, "qdisc", "add", "dev", one, "ingress"],
            ["tc", "-n", machine, "filter", "add", "dev", one, "ingress", "matchall",
             "action", "mirred", "egress", "redirect", "dev", other],
        ]  # fmt: skip
    return steps


def ready(install_id: str) -> bool:
    proxy = proxy_netns(install_id)
    argv = ["ip", "netns", "exec", proxy, "nft", "list", "table", "inet", "hostbox"]
    return subprocess.run(argv, capture_output=True).returncode == 0


def members(install_id: str) -> set[int]:
    """The uids whose end is in the proxy namespace. It raises rather than guess."""
    argv = ["ip", "-n", proxy_netns(install_id), "-j", "link", "show"]
    said = subprocess.run(argv, capture_output=True, text=True)
    if said.returncode:
        raise base.RuntimeUnavailable(f"ip: {said.stderr.strip()[-300:]}")
    names = [link["ifname"] for link in json.loads(said.stdout)]
    return {int(n[2:]) for n in names if n.startswith("hb") and n[2:].isdigit()}


def run(argv: list[str], given: str | None = None) -> None:
    done = subprocess.run(argv, input=given, capture_output=True, text=True)
    if done.returncode:
        raise base.RuntimeUnavailable(f"{argv[0]}: {done.stderr.strip()[-300:]}")


def attempt(argv: list[str]) -> None:
    """A teardown step whose object may be gone already."""
    subprocess.run(argv, capture_output=True)


def holds(argv: list[str]) -> bool:
    return subprocess.run(argv, capture_output=True).returncode == 0


def nat(install_id: str) -> str:
    return NAT.format(name=proxy_netns(install_id), link=out_link(install_id))


def forward_chain() -> str | None:
    """Where the host's iptables would drop the route out: Docker's chain for the
    owner's own rules, or a FORWARD chain whose policy drops. None where neither."""
    if not shutil.which("iptables"):
        return None
    docker = ["iptables", "-n", "-L", DOCKER_CHAIN]
    if subprocess.run(docker, capture_output=True).returncode == 0:
        return DOCKER_CHAIN
    argv = ["iptables", "-S", "FORWARD"]
    said = subprocess.run(argv, capture_output=True, text=True).stdout.splitlines()
    return "FORWARD" if "-P FORWARD DROP" in said else None


def forward_rules(install_id: str, chain: str) -> list[list[str]]:
    """What the proxy sends out its route, and the replies to it, and nothing else."""
    link = out_link(install_id)
    replies = ["-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED"]
    return [
        [chain, "-i", link, "-j", "ACCEPT"],
        [chain, "-o", link, *replies, "-j", "ACCEPT"],
    ]


def open_forward(install_id: str) -> None:
    """A rule already in is left as it is, so running this again leaves one copy."""
    if chain := forward_chain():
        for rule in forward_rules(install_id, chain):
            if not holds(["iptables", "-C", *rule]):
                run(["iptables", "-I", *rule])


def close_forward(install_id: str) -> None:
    """From both chains, since Docker may have come or gone since they went in."""
    if shutil.which("iptables"):
        for chain in (DOCKER_CHAIN, "FORWARD"):
            for rule in forward_rules(install_id, chain):
                attempt(["iptables", "-D", *rule])


def resolver() -> str:
    """The host's resolver list, or systemd-resolved's upstream servers when it names
    a stub on the host's loopback, which the proxy namespace cannot reach."""
    lines = [line.split() for line in RESOLV.read_text().splitlines()]
    servers = [words[1] for words in lines if words[:1] == ["nameserver"] and words[1:]]
    stub = any(server.startswith(("127.", "::1")) for server in servers)
    return str(UPSTREAM if stub else RESOLV)


def proxy_argv(install_id: str, resolver: str, control: int) -> list[str]:
    """The proxy as uid 65534 with no capabilities and no way to gain one, reading
    its code from stdin, so it opens no file of hostbox's."""
    return [
        "ip", "netns", "exec", proxy_netns(install_id), "sh", "-c", BIND_RESOLVER,
        resolver, "setpriv", f"--reuid={PROXY_UID}", f"--regid={PROXY_UID}",
        "--clear-groups", "--inh-caps=-all", "--bounding-set=-all", "--no-new-privs",
        PYTHON, "-I", "-B", "-c", LOADER, "listen", str(control),
    ]  # fmt: skip


def code() -> str:
    names = ("authority", "proxy", "control")
    return json.dumps({name: (HERE / f"{name}.py").read_text() for name in names})


def start_proxy(install_id: str, control: Path, given: str) -> subprocess.Popen:
    control.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(control))
        os.chmod(control, 0o600)
        listener.listen()
        argv = proxy_argv(install_id, resolver(), listener.fileno())
        proxy = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, cwd="/",
            pass_fds=(listener.fileno(),), text=True,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )  # fmt: skip
    try:
        proxy.stdin.write(given)
        proxy.stdin.close()
    except OSError:
        pass
    return proxy


def netns_pids(install_id: str) -> list[int]:
    argv = ["ip", "netns", "pids", proxy_netns(install_id)]
    said = subprocess.run(argv, capture_output=True, text=True).stdout
    return [int(pid) for pid in said.split()]


def policy(vms, allowed: dict[str, list[str]], grant=lambda name: None) -> list[dict]:
    return [
        dict(zip(("local", "peer"), addresses(vm.net)[2:], strict=True))
        | {"machine": m, "hosts": list(allowed.get(m, vm.hosts))}
        | granted(vm.secrets, grant)
        for vm in vms
        for m in [vm.machine_id]
    ]


def ask(path: Path, request: dict) -> dict:
    """One request over the proxy's control socket, and its answer."""
    try:
        with socket.socket(socket.AF_UNIX) as control:
            control.settimeout(ASK_SECONDS)
            control.connect(str(path))
            control.sendall(json.dumps(request).encode())
            control.shutdown(socket.SHUT_WR)
            said = b"".join(iter(lambda: control.recv(65536), b""))
        answer = json.loads(said)
    except (OSError, ValueError) as why:
        raise base.RuntimeUnavailable(f"the proxy did not answer: {why!r}") from why
    if not isinstance(answer, dict) or "error" in answer:
        raise base.RuntimeUnavailable(f"the proxy said {said[-200:]!r}")
    return answer
