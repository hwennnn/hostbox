import hashlib
import io
import json
import os
import shutil
import tarfile
import zipfile
from contextlib import suppress
from pathlib import Path

from hostbox.host import install
from hostbox.host.box import Failed
from hostbox.host.probe import HostFacts
from hostbox.host.release import Release, sha256

FACTS = HostFacts(
    mem_total_mib=16384, mem_available_mib=15300, cpus=8, disk_free_gib=240,
    kvm_failed=None, virt="none", system="Linux", uid="0", arch="x86_64",
    systemd=True,
    cgroup_controllers=frozenset({"memory", "pids", "cpu", "cpuset", "io"}),
    distribution="ubuntu 24.04", docker_version="29.1.0", tailscale_running=False,
    port_holder="", install_id="", metadata_reachable=False, containers=(),
    memory_users=(), docker_denied=False, quota_mount=True, data_mounted=True,
    docker_engine=True,
)  # fmt: skip
READ_ONLY = {
    "getent", "nft --version", "xfs_quota -V", "docker --version", "docker version",
    "docker image inspect", "docker image ls", "docker info", "docker ps",
    "iptables -n -L", "iptables -S",
    "sudo -n printenv PATH", "apt-get --version", "curl --version",
    "sh -c f=\"$1/.hostbox-dirty-check",  # its unit removes what it writes
}  # fmt: skip
LIVE = "sys/fs/cgroup/hostbox.slice"
PINS = ("run/systemd/system.control/hostbox.slice.d",
        "etc/systemd/system.control/hostbox.slice.d")  # fmt: skip
HEADER = (
    '# This is a drop-in unit file extension, created via "systemctl set-property"\n'
    "# or an equivalent operation. Do not edit.\n"
)
STARTS = ("enable --now hostboxd", "start hostboxd", "restart hostboxd")
POOL_STARTS = (
    "systemctl enable --now hostbox-pool.service",
    "systemctl start hostbox-pool.service",
)
POOL_STOPS = (
    "systemctl disable --now hostbox-pool.service",
    "systemctl stop hostbox-pool.service",
)
LOOP = "sys/block/loop0/loop/backing_file"
PROXY_FILE = b"FROM debian:trixie-slim\n"  # the installed proxy's one file
PROXY = f"hostbox-egress:{hashlib.sha256(PROXY_FILE).hexdigest()[:12]}"


class Machine:
    """The commands an install runs, against a host that is only a folder."""

    def __init__(self, root):
        self.root, self.calls = root, []
        self.users, self.images, self.running = set(), set(), False
        self.state = ""  # what systemd says of hostboxd, when a test sets it
        self.groups, self.containers = set(), set()
        self.owners = {}  # a container's `hostbox.install` label, where it has one

    def gid(self, group):
        self.groups.add(group)
        return os.getegid()

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        self.calls.append(argv)
        said = " ".join(argv)
        if argv[0].endswith("/uv") and argv[1] == "pip":
            home = Path(argv[argv.index("--python") + 1])
            home = home if home.is_relative_to(self.root) else self.root / str(home)[1:]
            home.parent.mkdir(parents=True, exist_ok=True)
            (home.parent / "hostbox").touch()
            proxy = home.parent.parent / "lib/python3.13/site-packages/hostbox/egress"
            proxy.mkdir(parents=True, exist_ok=True)
            (proxy / "Dockerfile").write_bytes(PROXY_FILE)
            for wheel in Path(argv[argv.index("--find-links") + 1]).glob("hostbox-*"):
                dist = proxy.parent.parent / f"{wheel.name.rsplit("-", 3)[0]}.dist-info"
                dist.mkdir(exist_ok=True)
                with suppress(FileExistsError), zipfile.ZipFile(wheel) as zipped:
                    (dist / "RECORD").open("xb").close()
                    (dist / "RECORD").write_bytes(zipped.read(f"{dist.name}/RECORD"))
        elif argv[:3] == ("docker", "load", "-i") and argv[3].endswith("egress.tar"):
            with tarfile.open(argv[3]) as archive:
                [said] = json.load(archive.extractfile("manifest.json"))
                self.images |= {*said["RepoTags"]}
        elif said.startswith("getent passwd") and argv[2] not in self.users:
            raise Failed("no such user")
        elif argv[0] == "useradd":
            self.users.add(argv[-1])
        elif argv[0] == "fallocate":
            os.truncate(argv[-1], int(argv[2][:-1]) * 2**30)
        elif said in POOL_STARTS:
            mount(self.root)
        elif said in POOL_STOPS or argv[:2] == ("umount", "-d"):
            if (self.root / "proc/self/mountinfo").exists():
                unmount(self.root)
        elif argv[:2] == ("mount", "-o"):
            mount(self.root, argv[2].removeprefix("remount,") == "nodev")
        elif argv[0] == "usermod":
            self.add_subordinate(argv)
        elif argv[:2] == ("docker", "tag"):
            self.images.update(argv[2:4])
        elif said == "docker version --format {{.Server.Version}}":
            return f"{FACTS.docker_version}\n"
        elif said.startswith("docker image inspect") and argv[-1] not in self.images:
            raise Failed(f"docker failed: Error: No such image: {argv[-1]}")
        elif said == f"docker image inspect --format {{{{.Id}}}} {PROXY}":
            return f"sha256:{'e' * 64}\n"
        elif said.startswith("docker image inspect --format {{json .RepoTags}}"):
            return "[]\n"  # the stand-in tracks no tag of an image by its id
        elif argv[:4] == ("docker", "rm", "--force", "--volumes"):
            self.containers -= set(argv[4:])
        elif said.startswith("docker ps -a --filter label=hostbox.hold "):
            rows = (f"{n}\t{self.owners.get(n, '')}\n" for n in sorted(self.containers))
            return "".join(rows)
        elif argv[:2] == ("docker", "rmi") and any(
            name.endswith(f"-{argv[2]}") for name in self.containers
        ):
            raise Failed(f"conflict: a container is using {argv[2]}")
        elif said == "systemctl is-active --quiet hostboxd" and not self.running:
            raise Failed("inactive")
        elif said == "systemctl show -p ActiveState --value hostboxd":
            return self.state or ("active" if self.running else "inactive")
        elif said in ("systemctl enable --now hostboxd", "systemctl start hostboxd"):
            self.running = True
        elif said == "systemctl stop hostboxd":
            self.running = False
        return ""

    def add_subordinate(self, argv):
        for flag, span in zip(argv[1:-1:2], argv[2:-1:2], strict=True):
            first, last = map(int, span.split("-"))
            name = {"--add-subuids": "subuid", "--add-subgids": "subgid"}[flag]
            with (self.root / "etc" / name).open("a") as rows:
                rows.write(f"{argv[-1]}:{first}:{last - first + 1}\n")

    def changing(self):
        def reads(call):
            said = " ".join(call)
            asked = "is-active" in said or said.startswith("systemctl show ")
            return asked or any(said.startswith(r) for r in READ_ONLY)

        return [call for call in self.calls if not reads(call)]


class Systemd(Machine):
    """A Machine whose systemd runs hostbox.slice: a drop-in that `set-property`
    wrote outranks the unit at every start and reload, until a reboot. `reapplies`
    says whether a reload applies a changed unit to the running slice, as systemd
    255 does (measured); an older one may only at the next start."""

    def __init__(self, root, reapplies=True):
        super().__init__(root)
        self.reapplies, self.slice = reapplies, False

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        said = " ".join(argv[1:]) if argv[0] == "systemctl" else ""
        if said == "is-active --quiet hostbox.slice" and not self.slice:
            self.calls.append(argv)
            raise Failed("inactive")
        out = super().__call__(argv)
        if argv[1:4] == ("set-property", "--runtime", "hostbox.slice"):
            for setting in argv[4:]:
                pin(self.root, PINS[0], setting)
            self.realize()
        elif said in STARTS and not self.slice or said == "daemon-reload" and (
            self.slice and self.reapplies
        ):
            self.slice = True
            self.realize()
        elif said == "stop hostbox.slice":
            self.slice = False
            shutil.rmtree(self.root / LIVE, ignore_errors=True)
        return out

    def realize(self):
        unit = self.root / "etc/systemd/system/hostbox.slice"
        pins = (p for d in PINS for p in sorted((self.root / d).glob("*")))
        text = "".join(p.read_text() for p in (unit, *pins) if p.exists())
        found = dict(line.partition("=")[::2] for line in text.splitlines())
        live = self.root / LIVE
        live.mkdir(parents=True, exist_ok=True)
        memory = found["MemoryMax"]
        size = int(memory[:-1]) << 20 if memory.endswith("M") else int(memory)
        (live / "memory.max").write_text(f"{size}\n")
        (live / "cpuset.cpus").write_text(f"{found['AllowedCPUs']}\n")

    def live(self):
        memory, cpus = (self.root / LIVE / n for n in ("memory.max", "cpuset.cpus"))
        return int(memory.read_text()), cpus.read_text().strip()


def pin(root, folder, setting):
    """A drop-in as `systemctl set-property` writes it."""
    path = root / folder / f"50-{setting.partition('=')[0]}.conf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{HEADER}[Slice]\n{setting}\n")


def mount(root, nodev=None):
    """The pool's unit mounts the pool, and what is inside it shows at the folder."""
    data, inside = root / "var/lib/hostbox", root / "inside-the-pool"
    if inside.is_dir():
        data.rmdir()
        inside.rename(data)
    if nodev is None:
        unit = root / "etc/systemd/system/hostbox-pool.service"
        nodev = "nodev" in unit.read_text() if unit.exists() else False
    options = "rw,nosuid,nodev" if nodev else "rw,nosuid"
    info = root / "proc/self/mountinfo"
    info.parent.mkdir(parents=True, exist_ok=True)
    line = f"36 25 7:0 / /var/lib/hostbox {options} - xfs /dev/loop0 rw,prjquota\n"
    info.write_text(line)
    (root / LOOP).parent.mkdir(parents=True, exist_ok=True)
    (root / LOOP).write_text("/var/lib/hostbox-pool.img\n")


def unmount(root):
    data = root / "var/lib/hostbox"
    data.rename(root / "inside-the-pool")
    data.mkdir(mode=0o700)
    (root / "proc/self/mountinfo").unlink(missing_ok=True)
    (root / LOOP).unlink(missing_ok=True)
    for folder in Path(LOOP).parents[:-1]:  # what mount made, as a detach takes it
        with suppress(OSError):
            (root / folder).rmdir()


def proxy_archive(path, tags=(PROXY,)):
    """The proxy's image as `docker save` writes it, with no layer, under `tags`."""
    config = b"{}"
    blob = f"blobs/sha256/{hashlib.sha256(config).hexdigest()}"
    said = json.dumps([{"Config": blob, "RepoTags": [*tags], "Layers": []}]).encode()
    with tarfile.open(path, "w") as archive:
        for name, data in ((blob, config), ("manifest.json", said)):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


def release_at(folder, version="0.1.0", image="aaaaaaaaaaaa", body=b"image"):
    (folder / "templates").mkdir(parents=True)
    (folder / "python").mkdir()
    (folder / "wheels").mkdir()
    (folder / "uv").touch()
    (folder / "templates/base.tar").write_bytes(body)
    templates = {
        "base": {
            "version": image,
            "file": "templates/base.tar",
            "sha256": sha256(folder / "templates/base.tar"),
        }
    }
    proxy = folder / "templates/egress.tar"
    proxy_archive(proxy)
    dist = f"hostbox-{version}.dist-info"
    with zipfile.ZipFile(folder / f"wheels/{dist[:-10]}-py3-none-any.whl", "w") as w:
        w.writestr("hostbox/egress/Dockerfile", PROXY_FILE)  # the proxy's one file
        w.writestr(f"{dist}/RECORD", f"{dist}/RECORD,,\n")
    egress = {"file": "templates/egress.tar", "sha256": sha256(proxy), "tag": PROXY}
    manifest = {"version": version, "templates": templates, "egress": egress}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return Release.at(folder)


def tree(root):
    found = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            sparse = path.stat().st_size > 2**20
            body = path.stat().st_size if sparse else path.read_bytes()
            found[path] = (body, path.stat().st_mtime_ns)
        elif path.is_symlink():
            found[path] = path.readlink()
    return found


def spoil_opt(root, kind):
    """Leave the link alone and put something hostbox did not make in /opt/hostbox."""
    opt, theirs = root / "opt/hostbox", root / "theirs"
    (theirs / "0.1.0/python").mkdir(parents=True)
    (theirs / "0.1.0/python/data").write_text("theirs")
    if kind == "stray file":
        (opt / "app.conf").write_text("theirs")
    elif kind == "home is a link":
        shutil.rmtree(opt / "0.1.0")
        (opt / "0.1.0").symlink_to(theirs / "0.1.0")
    elif kind == "home has no mark":
        shutil.rmtree(opt / "0.1.0")
        shutil.copytree(theirs / "0.1.0", opt / "0.1.0")
    else:
        shutil.rmtree(opt)
    if kind == "link":
        opt.symlink_to(theirs)
    elif kind == "file":
        opt.write_text("theirs")
    elif kind == "empty folder":
        opt.mkdir()
    return opt


def vm_release_at(folder, version="0.1.0", rootfs=b"rootfs", kernel=b"kernel"):
    """A release that carries Firecracker: the two binaries, a kernel, and a rootfs."""
    release_at(folder, version)
    (folder / "bin").mkdir()
    files = {
        "firecracker": "bin/firecracker", "jailer": "bin/jailer",
        "kernel": "templates/vmlinux-6.1.188", "rootfs": "templates/base.ext4",
    }  # fmt: skip
    for name, file in files.items():
        made = {"rootfs": rootfs, "kernel": kernel}.get(name, name.encode())
        (folder / file).write_bytes(made)
    vm = {name: {"file": f, "sha256": sha256(folder / f)} for name, f in files.items()}
    manifest = json.loads((folder / "manifest.json").read_text()) | {"vm": vm}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return Release.at(folder)


def recovered(box, machine, release, capsys, facts=FACTS) -> tuple[list, str]:
    """A rerun after config.toml is lost, which refuses any question it is asked."""
    asked, _ = [], capsys.readouterr()
    (machine.root / "etc/hostbox/config.toml").unlink()
    install.install(box, release, facts, resized=lambda *pools: asked.append(pools))
    return asked, " ".join(capsys.readouterr().err.split())
