import copy
import os
import re
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import hostbox.daemon as daemon
import hostbox.runtime.docker as docker
import hostbox.runtime.firecracker as firecracker
import hostbox.runtime.microvm_net as microvm_net
from hostbox.cli.main import main
from hostbox.host.units import FIREWALL, GUEST_INTERFACES
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker_socket import Engine


def without(*keys):
    def change(body):
        for key in keys:
            del body["HostConfig"][key]

    return change


def without_tmpfs_option(option):
    def change(body):
        tmpfs = body["HostConfig"]["Tmpfs"]
        for path, options in tmpfs.items():
            tmpfs[path] = re.sub(rf",{option}=\w+", "", options)

    return change


def without_blkio(body):
    for key in [key for key in body["HostConfig"] if key.startswith("Blkio")]:
        del body["HostConfig"][key]


def privileged(body):
    host = body["HostConfig"]
    del host["CapDrop"]
    host["Privileged"] = True


def seccomp_off(body):
    body["HostConfig"]["SecurityOpt"].append("seccomp=unconfined")


def no_new_privileges_off(body):
    body["HostConfig"]["SecurityOpt"].remove("no-new-privileges")


def without_declared_covers(body):
    """A machine's body loses the tmpfs at each path its image declares a volume at."""
    if body.get("Entrypoint") == ["/usr/local/bin/hostbox-init"]:
        tmpfs = body["HostConfig"]["Tmpfs"]
        for path in set(tmpfs) - {"/tmp", "/run", "/run/hostbox-desktop", "/dev/shm"}:
            del tmpfs[path]


STAND_INS = {"listed.hostbox.test": "11.88.0.2", "second.hostbox.test": "11.88.0.3"}


def stand_ins(body):
    """The proxy finds the test's hosts and trusts the test's authority alone."""
    if body["Labels"].get("hostbox.egress") == "proxy":
        body["Env"] = ["SSL_CERT_FILE=/trust/ca.pem"]
        body["HostConfig"]["Binds"] = [f"{os.environ['HOSTBOX_TEST_TRUST']}:/trust:ro"]
        hosts = [f"{name}:{address}" for name, address in STAND_INS.items()]
        body["HostConfig"]["ExtraHosts"] = hosts


CHANGES = {
    "pids": without("PidsLimit"),
    "memory": without("Memory", "MemorySwap"),
    "tmpfs_size": without_tmpfs_option("size"),
    "tmpfs_inodes": without_tmpfs_option("nr_inodes"),
    "log": without("LogConfig"),
    "cpu": without("NanoCpus"),
    "io": without_blkio,
    "privileged": privileged,
    "seccomp": seccomp_off,
    "no_new_privileges": no_new_privileges_off,
    "nofile": without("Ulimits"),
    "stand_ins": stand_ins,
    "declared": without_declared_covers,
}
SHARED_UID = "201000"
READY_SECONDS = 30
LAUNCHED: list[subprocess.Popen] = []
FIREWALL_RULES = {
    "metadata_rule": f'iifname "{GUEST_INTERFACES}" ip daddr 169.254.0.0/16 drop',
    "host_rule": f'iifname "{GUEST_INTERFACES}" drop',
}


def can_load_firewall() -> bool:
    return sys.platform == "linux" and os.geteuid() == 0 and bool(shutil.which("nft"))


def load_firewall(without: str | None = None) -> None:
    """The installer's table, less at most one rule."""
    lines = FIREWALL.format(guests=GUEST_INTERFACES).splitlines(keepends=True)
    gone = FIREWALL_RULES.get(without)
    table = "".join(line for line in lines if line.strip() != gone)
    subprocess.run(["nft", "-f", "-"], input=table, text=True, check=True)


def without_cpu_max(argv):
    limit = next(word for word in argv if word.startswith("cpu.max="))
    at = argv.index(limit)
    return argv[: at - 1] + argv[at + 1 :]


def without_seccomp(argv):
    return [*argv, "--no-seccomp"]


def without_rate_limiters(config):
    for drive in config["drives"]:
        del drive["rate_limiter"]
    return config


def without_operation_buckets(config):
    for drive in config["drives"]:
        del drive["rate_limiter"]["ops"]
    return config


def with_console(config):
    boot = config["boot-source"]
    boot["boot_args"] = boot["boot_args"].replace("8250.nr_uarts=0", "console=ttyS0")
    return config


def without_daemonize(argv):
    return [word for word in argv if word != "--daemonize"]


def keeping_output(run):
    """A jailer that keeps its output runs on, so nothing waits for it to end."""

    def launch(*argv):
        words = [str(word) for word in argv]
        if "--exec-file" not in words:
            return run(*argv)
        base = words[words.index("--chroot-base-dir") + 1]
        jail = Path(base) / "firecracker" / words[words.index("--id") + 1] / "root"
        with (jail / "console").open("wb") as console:
            jailer = subprocess.Popen(
                words, stdin=subprocess.DEVNULL, stdout=console, stderr=console
            )
        LAUNCHED.append(jailer)
        deadline = monotonic() + READY_SECONDS
        while not (jail / "fc.sock").exists():
            if jailer.poll() is not None:
                raise RuntimeUnavailable(f"the jailer ended with {jailer.returncode}")
            if monotonic() > deadline:
                jailer.kill()
                jailer.wait()
                raise RuntimeUnavailable(f"no API socket after {READY_SECONDS} s")
            sleep(0.01)
        Thread(target=jailer.wait, daemon=True).start()

    return launch


JAILER = {"cpu": without_cpu_max, "log": without_daemonize, "seccomp": without_seccomp}
VM_CONFIG = {
    "io": without_rate_limiters,
    "io_operations": without_operation_buckets,
    "log": with_console,
}


def changed(real, change):
    return lambda *given: change(real(*given))


def bridged(joined):
    """Every microVM's end of its veth joins one bridge in the proxy namespace."""

    def steps(install_id, uid, index):
        proxy = microvm_net.proxy_netns(install_id)
        shared = ["ip", "-n", proxy, "link", "add", "shared", "type", "bridge"]
        made = subprocess.run(shared, capture_output=True, text=True)
        if made.returncode and "exists" not in made.stderr:
            raise RuntimeUnavailable(made.stderr)
        end = microvm_net.proxy_end(uid)
        joins = [["ip", "-n", proxy, "link", "set", "shared", "up"],
                 ["ip", "-n", proxy, "link", "set", end, "master", "shared"]]
        return [*joined(install_id, uid, index), *joins]

    return steps


def shared_microvm_network():
    """One subnet and one bridge for all guests, in a proxy namespace that forwards."""
    microvm_net.PREFIX = 24
    microvm_net.joined = bridged(microvm_net.joined)
    table = microvm_net.TABLE.replace("        fib saddr . iif oif missing drop\n", "")
    forward = "hook forward priority filter; policy "
    microvm_net.TABLE = table.replace(f"{forward}drop;", f"{forward}accept;")


def stand_in_proxy(argv_of):
    """The microVM proxy finds the test's hosts and trusts their authority alone."""
    def argv(install_id, resolver, control, uid):
        words = argv_of(install_id, resolver, control, uid)
        trust = os.environ["HOSTBOX_TEST_TRUST"]
        words[6] = (f"mount --bind {trust} /mnt && mount --bind /mnt/hosts /etc/hosts "
                    f"&& export SSL_CERT_FILE=/mnt/ca.pem && {words[6]}")  # fmt: skip
        return words

    return argv


def weaken_microvm(name):
    if name == "stand_ins":
        microvm_net.proxy_argv = stand_in_proxy(microvm_net.proxy_argv)
    if name == "shared_network":
        shared_microvm_network()
    if name == "proxy_uid":
        firecracker.FirecrackerRuntime._proxy_uid = lambda self: 65534
    if name in JAILER:
        firecracker.jailer_args = changed(firecracker.jailer_args, JAILER[name])
    if name in VM_CONFIG:
        firecracker.vm_config = changed(firecracker.vm_config, VM_CONFIG[name])
    if name == "log":
        firecracker._run = keeping_output(firecracker._run)


class Weakened(Engine):
    """The test's connection to the engine, minus one field of the create body."""

    def __init__(self, change):
        super().__init__()
        self.change = change

    async def request(self, method, path, body=None, **options):
        if path.startswith("/containers/create"):
            body = copy.deepcopy(body)
            self.change(body)
        return await super().request(method, path, body, **options)


class ExecsAsRoot(Weakened):
    async def request(self, method, path, body=None, **options):
        if method == "POST" and path.endswith("/exec"):
            body = body | {"User": "0:0"}
        return await super().request(method, path, body, **options)


class SharedUid(Engine):
    async def request(self, method, path, body=None, **options):
        if path == "/volumes/create" and docker.UID in body["Labels"]:
            body = body | {"Labels": body["Labels"] | {docker.UID: SHARED_UID}}
        return await super().request(method, path, body, **options)


class SharedNetwork(Engine):
    """Every guest joins one network, as if the engine did not keep bridges apart."""

    async def request(self, method, path, body=None, **options):
        if path.startswith("/containers/create") and "NetworkingConfig" in body:
            name = f"hostbox-shared-{os.getpid()}"
            labels = {"hostbox.install": body["Labels"]["hostbox.install"]}
            made = {"Name": name, "Internal": True, "Labels": labels}
            await super().request("POST", "/networks/create", made)
            body = body | {"NetworkingConfig": {"EndpointsConfig": {name: {}}}}
            body["HostConfig"] = body["HostConfig"] | {"NetworkMode": name}
        return await super().request(method, path, body, **options)


class NoQuota(DiskPool):
    async def _limit(self, *_):
        pass


if __name__ == "__main__":
    name, *argv = sys.argv[1:]
    microvm_net.PYTHON = os.environ.get("HOSTBOX_TEST_PYTHON", microvm_net.PYTHON)
    weaken_microvm(name)
    if can_load_firewall():
        load_firewall(name)
    if name == "disk":
        daemon.DiskPool = NoQuota
    elif name == "shared_uid":
        docker.Engine = SharedUid
    elif name == "shared_network":
        docker.Engine = SharedNetwork
    elif name == "proxy_uid":
        docker.DockerRuntime._proxy_uid = lambda self: 65534
    elif name == "privileged":
        docker.Engine = partial(ExecsAsRoot, CHANGES[name])
    elif name in CHANGES:
        docker.Engine = partial(Weakened, CHANGES[name])
    daemon.PORT = 0
    daemon.uvicorn.Config = partial(daemon.uvicorn.Config, access_log=False)
    raise SystemExit(main(argv))
