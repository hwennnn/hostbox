"""A microVM's one route: a tap in its own namespace, wired by a veth pair to the
install's proxy namespace and to nothing else."""

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from contextlib import suppress
from pathlib import Path, PurePosixPath

from hostbox import durable
from hostbox.egress.docker import HERE, PORT, SUBNETS, addresses, granted
from hostbox.runtime import base

TAP, PEER, OUT = "tap0", "veth0", "out"
HOST_LINKS = Path("/sys/class/net")
PROC, NAMES = Path("/proc"), "run/netns"
HOST_MOUNTS = PROC / "1" / "ns" / "mnt"
NETNS_FOLDER, NETNS_RECORD = "/run/netns", "netns-mount"
PREFIX = 29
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
PRIVATE_TMP = "nosuid,nodev,noexec,mode=0700,uid={uid},gid={uid},size=4m"
BIND_RESOLVER = (
    f'mount --bind "$0" /etc/resolv.conf && mount -t tmpfs -o {PRIVATE_TMP} tmpfs /tmp '
    '&& exec "$@"'
)


def table(uid: int) -> str:
    return TABLE.format(port=PORT, out=OUT, uid=uid)


def proxy_netns(install_id: str) -> str:
    return f"hostbox-egress-{install_id}"


def machine_netns(uid: int) -> str:
    return f"hostbox-{uid}"


def on_host(argv: list[str]) -> list[str]:
    """In process 1's mount namespace. systemd gives hostboxd a mount namespace of
    its own, which a name bound there would die with and no other process sees. One
    bound in the host's reaches hostboxd's, and every later hostboxd's."""
    return ["nsenter", f"--mount={HOST_MOUNTS}", "--", *argv]


def is_namespace(path: Path) -> bool:
    try:
        return os.stat(path).st_dev == os.stat(PROC / "self" / "ns" / "net").st_dev
    except OSError:
        return False


def _mounts_at(mountinfo: str, place: str) -> tuple[dict[str, list[str]], list]:
    rows = [line.split(" - ")[0].split() for line in mountinfo.splitlines()]
    by_id = {row[0]: row for row in rows if len(row) > 4}
    return by_id, [row for row in by_id.values() if row[4] == place]


def self_bound(mountinfo: str, place: str = NETNS_FOLDER) -> bool:
    """Whether the one mount at `place` is the folder bound on itself, as `ip netns
    add` binds /run/netns: the file system of the mount beneath, at its own path."""
    by_id, found = _mounts_at(mountinfo, place)
    if len(found) != 1 or (below := by_id.get(found[0][1])) is None:
        return False
    try:
        inside = PurePosixPath(below[3]) / PurePosixPath(place).relative_to(below[4])
    except ValueError:
        return False
    return below[2] == found[0][2] and found[0][3] == str(inside)


def netns_unmounted() -> bool:
    with suppress(OSError):
        return not _mounts_at((PROC / "1" / "mountinfo").read_text(), NETNS_FOLDER)[1]
    return False


def made_netns_mount(record: Path) -> None:
    """The boot on which an `ip netns add` that found no mount of the folder ended
    well, synced, in the data folder, which no older release reads entry by entry.
    The uninstall trusts it only beside the bind's shape."""
    with suppress(OSError):
        this_boot = (PROC / "sys/kernel/random/boot_id").read_text().strip()
        durable.write(record, f"{this_boot}\n".encode())


def bind(held: Path, name: str) -> list[str]:
    return ["mount", "--no-canonicalize", "--bind", str(held), f"/{NAMES}/{name}"]


def recovered(folder: Path, name: str) -> list[str] | None:
    """The step for a name that is a file here and no namespace. Where the host holds
    it and this mount namespace takes nothing from the host's, as under `unshare -m`,
    it binds it here. Where an earlier hostboxd bound it in its own, it binds it on the
    host from a process that still sees it, such as the proxy that hostboxd started.
    Where nothing holds it, the namespace is gone, and it forgets the name."""
    if not (folder / name).exists() or is_namespace(folder / name):
        return None
    if is_namespace(host := PROC / "1" / "root" / NAMES / name):
        return bind(host, name)
    for process in PROC.iterdir():
        held = process / "root" / NAMES / name
        if process.name.isdigit() and is_namespace(held):
            return on_host(bind(held, name))
    return on_host(["ip", "netns", "delete", name])


def proxy_end(uid: int) -> str:
    return f"hb{uid}"


def proxy_mac(index: int) -> str:
    """The proxy end's link address, the same at each launch of one network."""
    return "02:68:62:" + ":".join(f"{index >> bits & 0xFF:02x}" for bits in (16, 8, 0))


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
         "peer", "name", end, "address", proxy_mac(index), "netns", proxy],
        ["ip", "-n", proxy, "addr", "add", f"{addresses(index)[2]}/{PREFIX}",
         "dev", end],
        ["ip", "-n", proxy, "link", "set", end, "up"],
    ]  # fmt: skip
    for one, other in ((TAP, PEER), (PEER, TAP)):
        steps += [
            ["ip", "-n", machine, "link", "set", one, "up"],
            ["tc", "-n", machine, "qdisc", "add", "dev", one, "ingress"],
            redirect(machine, one, other),
        ]
    return steps


def redirect(machine: str, one: str, other: str) -> list[str]:
    return ["tc", "-n", machine, "filter", "add", "dev", one, "ingress", "matchall",
            "action", "mirred", "egress", "redirect", "dev", other]  # fmt: skip


def held(uid: int) -> list[list[str]]:
    """What comes in from the proxy goes no further than the veth, and the link stays
    up: a carrier drop would cost the proxy its neighbour entry for the guest."""
    return [["tc", "-n", machine_netns(uid), "filter", "del", "dev", PEER, "ingress"]]


def let_in(uid: int) -> list[list[str]]:
    return [*held(uid), redirect(machine_netns(uid), PEER, TAP)]


def ready(install_id: str) -> bool:
    proxy = proxy_netns(install_id)
    argv = ["ip", "netns", "exec", proxy, "nft", "list", "table", "inet", "hostbox"]
    return subprocess.run(argv, capture_output=True).returncode == 0


def table_uids(install_id: str) -> list[str]:
    """The uids the proxy namespace's table lets out, as nft lists them."""
    proxy = proxy_netns(install_id)
    argv = ["ip", "netns", "exec", proxy, "nft", "list", "table", "inet", "hostbox"]
    said = subprocess.run(argv, capture_output=True, text=True)
    return re.findall(r"\bskuid (\S+)", said.stdout)


def load_table(install_id: str, uid: int) -> None:
    """The table lets this uid out and no other. One that already does is kept."""
    if table_uids(install_id) != [str(uid)]:
        load = ["ip", "netns", "exec", proxy_netns(install_id), "nft", "-f", "-"]
        run(load, table(uid))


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


def listed_nat(install_id: str) -> str | None:
    """The NAT table as nft lists it, or None when it is gone."""
    argv = ["nft", "list", "table", "ip", proxy_netns(install_id)]
    said = subprocess.run(argv, capture_output=True, text=True)
    return None if said.returncode else said.stdout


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


def open_forward(install_id: str) -> int:
    """A rule already in is left as it is, so running this again leaves one copy. It
    returns how many it inserted."""
    inserted = 0
    if chain := forward_chain():
        for rule in forward_rules(install_id, chain):
            if not holds(["iptables", "-C", *rule]):
                run(["iptables", "-I", *rule])
                inserted += 1
    return inserted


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


def proxy_argv(install_id: str, resolver: str, control: int, uid: int) -> list[str]:
    """The proxy as its install's uid with no capabilities and no way to gain one,
    reading its code from stdin, so it opens no file of hostbox's."""
    return [
        "ip", "netns", "exec", proxy_netns(install_id), "sh", "-c",
        BIND_RESOLVER.format(uid=uid), resolver, "setpriv", f"--reuid={uid}",
        f"--regid={uid}",
        "--clear-groups", "--inh-caps=-all", "--bounding-set=-all", "--no-new-privs",
        PYTHON, "-I", "-B", "-c", LOADER, "listen", str(control),
    ]  # fmt: skip


def code() -> str:
    names = ("authority", "proxy", "control")
    return json.dumps({name: (HERE / f"{name}.py").read_text() for name in names})


def start_proxy(
    install_id: str, control: Path, given: str, uid: int
) -> subprocess.Popen:
    control.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(control))
        os.chmod(control, 0o600)
        listener.listen()
        argv = proxy_argv(install_id, resolver(), listener.fileno(), uid)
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
