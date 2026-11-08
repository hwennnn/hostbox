import copy
import re
import subprocess
import sys
from functools import partial
from pathlib import Path
from time import sleep

import hostbox.daemon as daemon
import hostbox.runtime.docker as docker
import hostbox.runtime.firecracker as firecracker
from hostbox.cli.main import main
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
}
SHARED_UID = "201000"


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
            subprocess.Popen(
                words, stdin=subprocess.DEVNULL, stdout=console, stderr=console
            )
        while not (jail / "fc.sock").exists():
            sleep(0.01)

    return launch


JAILER = {"cpu": without_cpu_max, "log": without_daemonize, "seccomp": without_seccomp}
VM_CONFIG = {
    "io": without_rate_limiters,
    "io_operations": without_operation_buckets,
    "log": with_console,
}


def changed(real, change):
    return lambda *given: change(real(*given))


def weaken_microvm(name):
    if name in JAILER:
        firecracker.jailer_args = changed(firecracker.jailer_args, JAILER[name])
    if name in VM_CONFIG:
        firecracker.vm_config = changed(firecracker.vm_config, VM_CONFIG[name])
    if name == "log":
        firecracker._run = keeping_output(firecracker._run)


class Weakened(Engine):
    """The test's connection to the engine, minus one field of the create body."""

    def __init__(self, change):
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


class NoQuota(DiskPool):
    async def _limit(self, *_):
        pass


if __name__ == "__main__":
    name, *argv = sys.argv[1:]
    weaken_microvm(name)
    if name == "disk":
        daemon.DiskPool = NoQuota
    elif name == "shared_uid":
        docker.Engine = SharedUid
    elif name == "privileged":
        docker.Engine = partial(ExecsAsRoot, CHANGES[name])
    elif name in CHANGES:
        docker.Engine = partial(Weakened, CHANGES[name])
    daemon.PORT = 0
    daemon.uvicorn.Config = partial(daemon.uvicorn.Config, access_log=False)
    raise SystemExit(main(argv))
