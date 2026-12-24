import io
import json
import re
import shlex
from contextlib import nullcontext, redirect_stderr, redirect_stdout, suppress
from pathlib import Path

import pytest
from install_fakes import FACTS

from hostbox.cli import host as cli
from hostbox.cli.host import applying
from hostbox.cli.mac import flags
from hostbox.cli.parser import build
from hostbox.host import install as host
from hostbox.host import mac, opt
from hostbox.host.box import Failed
from hostbox.host.install import Options
from hostbox.host.mac import FORWARDS, Vm, bootstrap, handover, make, plan, template
from hostbox.host.plan import Refused
from hostbox.host.steps import Steps

GIB = 2**30
INSTALL_SH = Path(__file__).parents[2] / "install.sh"
WORK = "/tmp/hostbox.AbC12345"
DIGEST = "d" * 64
MOVE = r"\$2 < 10200000 && \$2 \+ \$3 > 200000 \{ \$2 = 10200000 \}"


@pytest.mark.parametrize(
    ("cpus", "memory_gib", "made"),
    [(8, 16, Vm(4, 4)), (12, 48, Vm(6, 12)), (1, 8, Vm(1, 4)), (24, 128, Vm(12, 16))],
)
def test_the_plan_takes_half_the_cpus_and_a_quarter_of_the_memory(
    cpus, memory_gib, made
):
    assert plan(cpus, memory_gib * GIB, "arm64", "15.1") == made
    assert made.disk_gib == 30


@pytest.mark.parametrize(("free_gib", "disk_gib"), [(26, 30), (120, 60), (500, 100)])
def test_the_sparse_disk_is_half_the_macs_free_space_from_30_to_100_gib(
    free_gib, disk_gib
):
    assert plan(8, 16 * GIB, "arm64", "15.1", free_gib * GIB).disk_gib == disk_gib


@pytest.mark.parametrize(
    ("machine", "macos", "reason"),
    [("x86_64", "15.1", "Intel"), ("arm64", "13.4.1", "13.5"), ("arm64", "12", "13.5")],
)
def test_a_mac_that_is_not_a_host_is_refused_with_the_reason(machine, macos, reason):
    with pytest.raises(Refused, match=reason) as refused:
        plan(8, 16 * GIB, machine, macos)
    assert "--client" in str(refused.value)


@pytest.mark.parametrize("nested", [True, False])
def test_the_template_holds_none_of_the_macs_folders_and_one_forward(nested):
    rendered = json.loads(template(Vm(4, 4), nested))
    assert rendered["mounts"] == []
    assert rendered["vmType"] == "vz"
    assert rendered["nestedVirtualization"] is nested
    assert rendered["containerd"] == {"system": False, "user": False}
    assert rendered["ssh"]["loadDotSSHPubKeys"] is False
    assert (rendered["cpus"], rendered["memory"], rendered["disk"]) == (
        4, "4GiB", "30GiB",
    )  # fmt: skip
    forward, rest = rendered["portForwards"]
    loopback = {"guestIP": "127.0.0.1", "hostIP": "127.0.0.1"}
    assert forward == loopback | {"guestPort": 8817, "hostPort": 8817, "proto": "tcp"}
    every = {"guestIP": "0.0.0.0", "guestIPMustBeZero": False, "proto": "any"}
    assert rest == every | {"ignore": True}
    (image,) = rendered["images"]
    assert image["arch"] == "aarch64"
    assert re.search(r"/noble/release-\d{8}/ubuntu-24\.04-server-cloudimg-arm64\.img$",
                     image["location"])  # fmt: skip
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", image["digest"])


def test_the_first_provision_moves_limas_subordinate_row_above_the_guest_uids():
    first = json.loads(template(Vm(4, 4), True))["provision"][0]
    assert first["mode"] == "system"
    for path in ("/etc/subuid", "/etc/subgid"):
        assert path in first["script"]
    assert re.search(MOVE, first["script"])
    assert "user='{{.User}}'" in first["script"]


def test_the_vm_keeps_its_ssh_host_key_across_boots():
    # Lima gives each boot a new cloud-init instance-id, for which cloud-init
    # would otherwise make new host keys, and the owner credential pins the key.
    keep = json.loads(template(Vm(4, 4), True))["provision"][1]
    assert keep == {"mode": "system", "script": f"#!/bin/sh\n{mac.KEEP_KEYS}\n"}
    assert mac.KEEP_KEYS == (
        "printf 'ssh_deletekeys: false\\n' > "
        "/etc/cloud/cloud.cfg.d/99-hostbox-keep-host-keys.cfg"
    )


class Lima:
    def __init__(self, tmp_path, *, vm=None, refuse_nested=False, broken=()):
        self.calls, self.templates, self.vm = [], [], vm
        self.refuse_nested, self.broken = refuse_nested, broken
        self.version = "limactl version 2.2.1\n"
        self.tarball = tmp_path / "hostbox-0.1.0-linux-arm64.tar.gz"
        self.saved, self.listener, self.runtime = [], None, "docker"
        self.copied = DIGEST

    def __call__(self, argv, heard=None):
        argv = tuple(argv)
        self.calls.append(argv)
        if heard and "--sha256" in argv:
            heard("hostbox: loading the base image took 12 s")
        if any(argv[: len(part)] == part for part in self.broken):
            raise Failed(f"{' '.join(argv)} failed: no")
        match argv:
            case ("limactl", "--version"):
                return self.version
            case ("limactl", "list", "--format", "json"):
                return json.dumps(self.vm) + "\n" if self.vm else ""
            case ("limactl", "create", *_, path):
                made = json.loads(open(path).read())
                self.templates.append(made)
                if self.refuse_nested and made["nestedVirtualization"]:
                    raise Failed("nested virtualization is not supported")
                config = {key: made[key] for key in LISTED}
                self.vm = {"name": "hostbox", "status": "Stopped", "config": config}
            case (*_, "hostbox", "host", "status", "--json"):
                return json.dumps({"installId": "i-1", "runtime": self.runtime})
            case (*_, "hostbox", "host", "status"):
                return f"hostbox 0.1.0, install i-1.\n{POOL}\nIsolation: none.\n"
            case (*_, "mktemp", "-d", _):
                return f"{WORK}\n"
            case (*_, "sha256sum", path):
                return f"{self.copied}  {path}\n"
        return ""

    def taken(self):
        self.calls.append(("taken",))
        return self.listener

    def make(self, flags=()):
        return make(
            self, Vm(4, 4), self.tarball, DIGEST,
            lambda *saved: self.saved.append(saved), taken=self.taken,
            ready=lambda: self.calls.append(("ready",)), flags=flags,
        )  # fmt: skip


SHELL = ("limactl", "shell", "--workdir", "/", "hostbox")
LISTED = ("message", "mounts", "portForwards", "ssh")
POOL = "Pool: 1 machines at once, 8448 MiB of memory, 9 GiB for all disks."
OURS = {key: json.loads(template(Vm(4, 4), True))[key] for key in LISTED}


@pytest.mark.parametrize("result", ["passed: ran uname", "skipped: disk budget spent"])
def test_the_mac_shows_the_linux_self_test_result(tmp_path, capsys, result):
    lima = Lima(tmp_path)
    line = f"Self-test {result}"

    def run(argv, heard=None):
        return (
            f"{line}\nhostbox connect elsewhere\n" if "install" in argv else lima(argv)
        )

    bootstrap(run, lima.tarball, DIGEST, ())
    assert capsys.readouterr().out == line + "\n"


def test_the_host_is_made_step_by_step(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(mac, "STEPS", Steps())
    lima = Lima(tmp_path)
    made = lima.make()
    assert mac.STEPS.took["loading the base image"] == 12
    assert (made["runtime"], made["pool"]) == ("docker", POOL)
    said = capsys.readouterr().err.splitlines()
    steps = ("finding limactl", "listing Lima's virtual machines",
             "making the virtual machine hostbox")  # fmt: skip
    assert said[:3] == [f"hostbox: {step} ..." for step in steps]
    assert "hostbox: installing hostbox in it ..." in said
    create = lima.calls[3]
    assert create[:4] == ("limactl", "create", "--tty=false", "--name=hostbox")
    kept = f"{WORK}/{lima.tarball.name}"
    own = ("--dedicated",)
    inner = [(*SHELL, "sudo", *argv) for argv in handover(WORK, kept, DIGEST, own)]
    assert lima.calls == [
        ("limactl", "--version"),
        ("limactl", "list", "--format", "json"),
        ("taken",),
        create,
        ("limactl", "list", "--format", "json"),
        ("limactl", "start", "--tty=false", "hostbox"),
        (*SHELL, "sudo", "sh", "-c", mac.KEEP_KEYS),
        ("limactl", "copy", str(lima.tarball), "hostbox:/tmp/"),
        (*SHELL, "sudo", "mktemp", "-d", "/tmp/hostbox.XXXXXXXX"),
        (*SHELL, "sudo", "cp", f"/tmp/{lima.tarball.name}", kept),
        (*SHELL, "sudo", "sha256sum", kept),
        *inner,
        (*SHELL, "sudo", "rm", "-rf", WORK, f"/tmp/{lima.tarball.name}"),
        ("ready",),
        (*SHELL, "sudo", "hostbox", "host", "status", "--json"),
        (*SHELL, "sudo", "hostbox", "host", "status"),
    ]  # fmt: skip
    assert [made["nestedVirtualization"] for made in lima.templates] == [True]
    assert lima.saved == [("i-1", lima)]


def test_a_refused_nested_vm_is_asked_for_once_more_without(tmp_path):
    lima = Lima(tmp_path, refuse_nested=True)
    lima.make()
    assert [made["nestedVirtualization"] for made in lima.templates] == [True, False]
    assert lima.saved == [("i-1", lima)]


def test_no_limactl_or_an_old_one_fetches_the_pinned_lima_first(tmp_path, monkeypatch):
    lima = Lima(tmp_path)
    lima.version = "limactl version 0.23.2"

    def fetch(run):
        lima.version = "limactl version 2.2.1"

    monkeypatch.setattr(opt, "fetch", fetch)
    lima.make()
    assert [call[1] for call in lima.calls[:3]] == ["--version", "--version", "list"]
    lima = Lima(tmp_path, broken=[("limactl", "--version")])
    with pytest.raises(Failed, match="running the Lima it fetched"):
        lima.make()
    assert lima.calls == [("limactl", "--version")] * 2


def test_a_vm_named_hostbox_that_hostbox_did_not_make_is_refused(tmp_path):
    theirs = {"name": "hostbox", "status": "Running", "config": {"cpus": 2}}
    lima = Lima(tmp_path, vm=theirs)
    with pytest.raises(Refused, match="hostbox did not make"):
        lima.make()
    assert [call[1] for call in lima.calls] == ["--version", "list"]


def test_a_vm_given_mounts_by_limas_own_config_is_refused(tmp_path):
    config = OURS | {"mounts": [{"location": "~"}]}
    lima = Lima(tmp_path, vm={"name": "hostbox", "status": "Stopped", "config": config})
    with pytest.raises(Refused, match="folders"):
        lima.make()


@pytest.mark.parametrize(
    "changed",
    [
        {"portForwards": [{"guestPort": 8817, "hostIP": "0.0.0.0"}, *FORWARDS]},
        {"portForwards": FORWARDS[:1]},
        {"portForwards": None},
        {"ssh": {"loadDotSSHPubKeys": True}},
        {"ssh": None},
    ],
)
def test_a_vm_whose_forwards_or_keys_limas_own_config_changed_is_refused(
    tmp_path, changed
):
    vm = {"name": "hostbox", "status": "Stopped", "config": OURS | changed}
    lima = Lima(tmp_path, vm=vm)
    with pytest.raises(Refused, match="forwards"):
        lima.make()
    assert not any(call[1] == "start" for call in lima.calls)


def test_a_listing_that_fills_in_each_rule_is_still_ours(tmp_path):
    filled = [rule | {"hostPortRange": [1, 65535]} for rule in FORWARDS]
    config = OURS | {"portForwards": filled}
    vm = {"name": "hostbox", "status": "Running", "config": config}
    lima = Lima(tmp_path, vm=vm)
    lima.make()
    assert lima.saved == [("i-1", lima)]


def test_a_run_after_a_failed_step_finishes_the_vm_it_made(tmp_path):
    lima = Lima(tmp_path, broken=[(*SHELL, "sudo", f"{WORK}/venv/bin/hostbox")])
    with pytest.raises(Failed, match="installing hostbox in it failed.*stays"):
        lima.make()
    lima.broken, lima.vm["status"], lima.calls = (), "Running", []
    lima.make()
    assert not any(call[1:2] in (("create",), ("start",)) for call in lima.calls)
    assert lima.saved == [("i-1", lima)]


def test_each_step_says_which_step_failed(tmp_path):
    steps = {
        ("limactl", "create"): "creating",
        ("limactl", "start"): "starting",
        ("limactl", "copy"): "copying the release",
        (*SHELL, "sudo", "mktemp"): "making a root-only folder",
        (*SHELL, "sudo", "cp"): "copying it to the root-only folder",
        (*SHELL, "sudo", "sha256sum"): "checking the release in it",
        (*SHELL, "sudo", "tar"): "unpacking the release",
        (*SHELL, "sudo", f"{WORK}/uv", "venv"): "making the venv",
        (*SHELL, "sudo", f"{WORK}/uv", "pip"): "installing the wheels",
        (*SHELL, "sudo", "hostbox", "host"): "reading the install",
    }
    for argv, name in steps.items():
        with pytest.raises(Failed, match=name):
            Lima(tmp_path, broken=[argv]).make()


@pytest.mark.parametrize("vm", [None, {"name": "hostbox", "status": "Stopped"}])
def test_a_listener_on_the_port_stops_the_install_before_anything_starts(tmp_path, vm):
    lima = Lima(tmp_path, vm=vm and vm | {"config": OURS})
    lima.listener = "Python (pid 4242)"
    with pytest.raises(Refused, match=r"Python \(pid 4242\).*:8817.*hostbox down"):
        lima.make()
    assert {call[1] for call in lima.calls if len(call) > 1} == {"--version", "list"}


def test_a_running_vm_holds_the_port_itself_and_takes_the_owners_flags(tmp_path):
    lima = Lima(tmp_path, vm={"name": "hostbox", "status": "Running", "config": OURS})
    lima.listener = "limactl (pid 99)"
    lima.make(flags=("--require-vm", "--runtime", "firecracker"))
    assert ("taken",) not in lima.calls
    # One made before the template kept its host key keeps it from now on.
    assert lima.calls[2] == (*SHELL, "sudo", "sh", "-c", mac.KEEP_KEYS)
    install = next(call for call in lima.calls if "--sha256" in call)
    assert install[-3:] == ("--require-vm", "--runtime", "firecracker")


def test_a_copy_that_differs_inside_is_not_unpacked_and_its_folder_goes(tmp_path):
    lima = Lima(tmp_path)
    lima.copied = "e" * 64
    with pytest.raises(Failed, match="checking the release in it failed.*not d{64}"):
        lima.make()
    assert not any("tar" in call for call in lima.calls)
    gone = (*SHELL, "sudo", "rm", "-rf", WORK, f"/tmp/{lima.tarball.name}")
    assert lima.calls[-1] == gone


def test_the_mac_hands_over_with_the_commands_install_sh_runs():
    text = INSTALL_SH.read_text().replace("\\\n", " ")
    lines = [shlex.split(line, comments=True) for line in text.splitlines()]
    for argv in handover("$work", "$tarball", "$digest", ("$@",)):
        assert list(argv) in lines




@pytest.mark.parametrize("sized", [["--resize"], ["--pool-mem-mib", "2048"]])
@pytest.mark.parametrize(
    ("given", "terminal"), [(["--yes"], False), ([], True), ([], False)]
)
def test_the_installer_inside_asks_on_the_mac_or_takes_its_yes(
    box, release, tmp_path, monkeypatch, capsys, given, terminal, sized
):
    """The installer in the virtual machine has no terminal, so its question is
    asked on the Mac, after what it showed, and a yes runs it again with --yes."""
    host.install(box, release, FACTS)
    lima, ran, mac_stdin = Lima(tmp_path), [], io.StringIO()
    mac_stdin.isatty = lambda: terminal
    monkeypatch.setattr(cli, "held", lambda _: None)
    monkeypatch.setattr(cli, "asked", lambda prompt: ran.append(prompt) or "y")

    def inside(argv, heard=None):
        if "--sha256" not in argv:
            return lima(argv)
        ran.append(" ".join(argv[argv.index("--sha256") + 2 :]))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), monkeypatch.context() as m:
            m.setattr("sys.stdin", io.StringIO())
            asks = cli.resize_confirmed(box, FACTS, "--yes" in argv)
            mib = int(argv[argv.index(sized[0]) + 1]) if sized[1:] else None
            options = Options(resize=not mib, mem_mib=mib)
            with suppress(Refused):
                host.install(box, release, FACTS, options, resized=asks)
                return out.getvalue()
        for line in [*err.getvalue().splitlines(), "hostbox: nothing is changed"]:
            heard(line)
        raise Failed(f"{argv} failed: hostbox: nothing is changed", out.getvalue())

    args = build().parse_args(["host", "install", "--from", "t", *sized, *given])
    said = " ".join(("--dedicated", *flags(args)))
    asks = terminal and not given
    runs = [said, "Apply? [y/N] ", f"{said} --yes"] if asks else [said]
    monkeypatch.setattr("sys.stdin", mac_stdin)
    refused = not (given or terminal)
    expected = pytest.raises(Refused, match="^nothing is changed$")
    with expected if refused else nullcontext():
        bootstrap(inside, lima.tarball, DIGEST, flags(args), applying)
    out, err = capsys.readouterr()
    assert ran == runs and err.count(mac.NEEDS_YES) == refused
    assert given or out.index("Now: ") < out.index("New: ")


def test_shutdown_bounds_strict_list_and_shell(monkeypatch):
    import subprocess

    from hostbox.host.box import strict

    seen = []

    def run(argv, **kwargs):
        seen.append((argv[1], kwargs.get("timeout")))
        state = "Running" if len(seen) == 1 else "Stopped"
        out = json.dumps({"name": mac.NAME, "status": state})
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", run)
    assert mac.asked_to_stop(strict, mac.NAME, lambda _: None) is None
    assert [verb for verb, _ in seen] == ["list", "shell", "list"]
    assert all(seconds and 0 < seconds <= 30 for _, seconds in seen)


def test_a_list_timeout_is_a_host_failure(monkeypatch):
    import subprocess

    from hostbox.host.box import strict

    def hung(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hung)
    with pytest.raises(Failed, match="timed out"):
        mac.status(strict, mac.NAME)
