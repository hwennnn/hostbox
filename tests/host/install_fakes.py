import json
import os
import shutil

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
)  # fmt: skip
READ_ONLY = {
    "getent", "nft --version", "xfs_quota -V", "docker --version",
    "docker image inspect", "docker ps", "iptables -n -L", "iptables -S",
}  # fmt: skip


class Machine:
    """The commands an install runs, against a host that is only a folder."""

    def __init__(self, root):
        self.root, self.calls = root, []
        self.users, self.images, self.running = set(), set(), False
        self.state = ""  # what systemd says of hostboxd, when a test sets it
        self.groups, self.containers = set(), set()

    def gid(self, group):
        self.groups.add(group)
        return os.getegid()

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        self.calls.append(argv)
        said = " ".join(argv)
        if argv[0].endswith("/uv") and argv[1] == "pip":
            home = self.root / argv[argv.index("--python") + 1].lstrip("/")
            home.parent.mkdir(parents=True, exist_ok=True)
            (home.parent / "hostbox").touch()
        elif said.startswith("getent passwd") and argv[2] not in self.users:
            raise Failed("no such user")
        elif argv[0] == "useradd":
            self.users.add(argv[-1])
        elif argv[0] == "fallocate":
            os.truncate(argv[-1], int(argv[2][:-1]) * 2**30)
        elif said == "systemctl enable --now hostbox-pool.service":
            mount(self.root)
        elif argv[:2] == ("mount", "-o"):
            mount(self.root, argv[2].removeprefix("remount,") == "nodev")
        elif argv[0] == "usermod":
            self.add_subordinate(argv)
        elif argv[:2] == ("docker", "tag"):
            self.images.add(argv[2])
        elif said.startswith("docker image inspect") and argv[-1] not in self.images:
            raise Failed("no such image")
        elif argv[:3] == ("docker", "rm", "--volumes"):
            self.containers -= set(argv[3:])
        elif said.startswith("docker ps -a --filter label=hostbox.hold "):
            return "\n".join(sorted(self.containers))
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


def unmount(root):
    data = root / "var/lib/hostbox"
    data.rename(root / "inside-the-pool")
    data.mkdir(mode=0o700)
    (root / "proc/self/mountinfo").unlink(missing_ok=True)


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
    manifest = {"version": version, "templates": templates}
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


def vm_release_at(folder, version="0.1.0", rootfs=b"rootfs"):
    """A release that carries Firecracker: the two binaries, a kernel, and a rootfs."""
    release_at(folder, version)
    (folder / "bin").mkdir()
    files = {
        "firecracker": "bin/firecracker", "jailer": "bin/jailer",
        "kernel": "templates/vmlinux-6.1.188", "rootfs": "templates/base.ext4",
    }  # fmt: skip
    for name, file in files.items():
        (folder / file).write_bytes(rootfs if name == "rootfs" else name.encode())
    vm = {name: {"file": f, "sha256": sha256(folder / f)} for name, f in files.items()}
    manifest = json.loads((folder / "manifest.json").read_text()) | {"vm": vm}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return Release.at(folder)
