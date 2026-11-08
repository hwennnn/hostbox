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
    memory_users=(), docker_denied=False, quota_mount=True,
)  # fmt: skip
READ_ONLY = {
    "getent", "nft --version", "xfs_quota -V", "docker --version",
    "docker image inspect",
}  # fmt: skip


class Machine:
    """The commands an install runs, against a host that is only a folder."""

    def __init__(self, root):
        self.root, self.calls = root, []
        self.users, self.images, self.running = set(), set(), False
        self.groups = set()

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
        elif argv[0] == "usermod":
            self.add_subordinate(argv)
        elif said.startswith("docker load"):
            self.images.add(said)
        elif said.startswith("docker image inspect") and not self.images:
            raise Failed("no such image")
        elif said == "systemctl is-active --quiet hostboxd" and not self.running:
            raise Failed("inactive")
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
            return "is-active" in said or any(said.startswith(r) for r in READ_ONLY)

        return [call for call in self.calls if not reads(call)]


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
            found[path] = (path.read_bytes(), path.stat().st_mtime_ns)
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
