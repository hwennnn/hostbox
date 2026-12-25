import json
import os
import stat
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS, Machine, release_at, tree

from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.install import Options
from hostbox.host.plan import Refused, pool_line, saved_pool
from hostbox.host.release import sha256
from hostbox.host.units import MARK
from hostbox.lock import hold

ROW = "hostbox:200000:10000000"


def test_a_plain_host_gets_no_disk_pool_and_an_honest_statement(box, machine, release):
    done = host.install(box, release, replace(FACTS, quota_mount=False))
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert "disk_pool" not in config
    assert config["cgroup_parent"] == "hostbox.slice"
    assert "target and not a limit" in done.statement
    assert "disk hold" not in done.statement
    assert config["isolation"]["statement"] == done.statement


def test_a_qualifying_mount_gets_the_disk_pool(box, machine, release):
    done = host.install(box, release, FACTS)
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert config["disk_pool"] == "/var/lib/hostbox"
    assert "disk hold" in done.statement


def test_a_small_disk_keeps_compute_capacity(box, machine, release):
    host.install(box, release, replace(FACTS, disk_free_gib=18))
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert config["pool"]["max_instances"] == 22
    assert config["limits"]["disk_budget_gib"] == 5


def test_install_writes_the_plan(box, machine, release):
    done = host.install(box, release, FACTS)
    root = machine.root
    config = tomllib.loads((root / "etc/hostbox/config.toml").read_text())
    assert config["runtime"] == "docker"
    assert config["cgroup_parent"] == "hostbox.slice"
    assert config["pool"]["max_instances"] == 22
    assert "dedicated" not in config["pool"]
    assert config["isolation"]["boundary"] == "shared_kernel"
    assert config["isolation"]["statement"] == done.statement
    assert "carries no Firecracker" in done.statement and "disk hold" in done.statement
    for unit in ("hostboxd.service", "hostbox.slice"):
        assert (root / "etc/systemd/system" / unit).is_file()
    assert (root / "etc/hostbox/firewall.nft").is_file()
    assert (root / "etc/sysctl.d/90-hostbox.conf").is_file()
    link = root / "usr/local/bin/hostbox"
    assert link.readlink() == root / "opt/hostbox/0.1.0/bin/hostbox"
    assert "hostbox" in machine.users and machine.running
    assert (root / "var/lib/hostbox/templates/base/aaaaaaaaaaaa").is_file()
    assert host.database_id(root / "var/lib/hostbox/hostbox.sqlite3") == done.install_id


def test_the_token_is_root_and_hostbox_only(box, machine, release):
    host.install(box, release, FACTS)
    token = machine.root / "etc/hostbox/token"
    assert stat.S_IMODE(token.stat().st_mode) == 0o640
    assert stat.S_IMODE(token.parent.stat().st_mode) == 0o750
    assert token.stat().st_gid == token.parent.stat().st_gid == os.getegid()
    assert machine.groups == {"hostbox"}


def test_install_stops_before_any_change_when_a_check_fails(box, machine, release):
    with pytest.raises(Refused, match="cgroup v2"):
        host.install(box, release, replace(FACTS, cgroup_controllers=frozenset()))
    assert machine.calls == [] and tree(machine.root) == {}


def test_an_unknown_distribution_needs_force(box, machine, release):
    other = replace(FACTS, distribution="arch")
    with pytest.raises(Refused, match="Distribution"):
        host.install(box, release, other)
    host.install(box, release, other, Options(force=True))


def test_a_vm_cannot_be_required_of_a_release_without_one(box, machine, release):
    with pytest.raises(Refused, match="carries no Firecracker"):
        host.install(box, release, FACTS, Options(require_vm=True))
    assert tree(machine.root) == {}


def test_rerun_changes_nothing(box, machine, release):
    host.install(box, release, FACTS)
    before, machine.calls = tree(machine.root), []
    busy = replace(FACTS, mem_available_mib=900, install_id="x", port_holder="hostboxd")
    host.install(box, release, busy)
    assert tree(machine.root) == before
    assert machine.changing() == []


def subordinate(machine):
    return [(machine.root / "etc" / name).read_text() for name in ("subuid", "subgid")]


def added_rows(machine):
    return [call for call in machine.calls if call[0] == "usermod"]


def test_the_guest_range_is_reserved_once(box, machine, release):
    (machine.root / "etc").mkdir()
    (machine.root / "etc/subuid").write_text("first:100000:65536\n")
    host.install(box, release, FACTS)
    assert subordinate(machine) == [f"first:100000:65536\n{ROW}\n", f"{ROW}\n"]
    host.install(box, release, replace(FACTS, install_id="x", port_holder="hostboxd"))
    assert subordinate(machine) == [f"first:100000:65536\n{ROW}\n", f"{ROW}\n"]
    assert added_rows(machine) == [(
        "usermod", "--add-subuids", "200000-10199999",
        "--add-subgids", "200000-10199999", "hostbox",
    )]  # fmt: skip


def test_a_rerun_adds_only_the_row_that_is_missing(box, machine, release):
    host.install(box, release, FACTS)
    (machine.root / "etc/subgid").write_text("")
    machine.calls = []
    host.install(box, release, replace(FACTS, install_id="x", port_holder="hostboxd"))
    assert subordinate(machine) == [f"{ROW}\n", f"{ROW}\n"]
    assert added_rows(machine) == [
        ("usermod", "--add-subgids", "200000-10199999", "hostbox")
    ]


def test_uninstall_leaves_the_range_with_the_user_that_holds_it(box, machine, release):
    host.install(box, release, FACTS)
    host.uninstall(box, lambda: None, "host", True, "host")
    assert subordinate(machine) == [f"{ROW}\n", f"{ROW}\n"]


def test_rerun_repairs_a_changed_unit_and_keeps_the_pool(box, machine, release):
    host.install(box, release, FACTS)
    unit = machine.root / "etc/systemd/system/hostbox.slice"
    wanted = unit.read_text()
    unit.write_text(f"{MARK}changed")
    machine.calls = []
    host.install(box, release, replace(FACTS, mem_available_mib=6000))
    assert unit.read_text() == wanted
    assert ("systemctl", "restart", "hostboxd") in machine.calls


def test_rerun_starts_a_stopped_hostboxd(box, machine, release):
    host.install(box, release, FACTS)
    machine.running = False
    host.install(box, release, FACTS)
    assert machine.running


def test_token_and_install_id_survive_a_rerun(box, machine, release):
    first = host.install(box, release, FACTS)
    token = (machine.root / "etc/hostbox/token").read_text()
    (machine.root / "etc/hostbox/config.toml").unlink()
    assert host.install(box, release, FACTS).install_id == first.install_id
    assert (machine.root / "etc/hostbox/token").read_text() == token


def test_another_installs_data_needs_adopt(box, machine, release):
    first = host.install(box, release, FACTS)
    host.uninstall(box, no_machines, "host")
    (machine.root / "etc/hostbox/install_id").unlink()
    with pytest.raises(Refused, match=first.install_id):
        host.install(box, release, FACTS)
    assert host.install(box, release, FACTS, Options(adopt=True)).install_id == (
        first.install_id
    )


def test_an_older_release_is_refused(box, machine, release, tmp_path):
    host.install(box, release, FACTS)
    (machine.root / "usr/local/bin/hostbox").unlink()
    (machine.root / "usr/local/bin/hostbox").symlink_to(
        machine.root / "opt/hostbox/0.2.0/bin/hostbox"
    )
    with pytest.raises(Refused, match="rollback"):
        host.install(box, release, FACTS)


def test_an_engine_that_is_there_is_never_replaced(box, machine, release):
    host.install(box, release, replace(FACTS, docker_version=""))
    assert not [call for call in machine.calls if "docker.io" in call]
    with_no_engine = Machine(machine.root / "fresh")
    with_no_engine.root.mkdir()

    def nothing_there(argv):
        missing = (("docker", "--version"), ("nft", "--version"), ("xfs_quota", "-V"))
        if tuple(argv[:2]) in missing:
            with_no_engine.calls.append(tuple(argv))
            raise Failed("no such command")
        return with_no_engine(argv)

    fresh = replace(box, root=with_no_engine.root, run=nothing_there)
    host.install(fresh, release, replace(FACTS, docker_version="", docker_engine=False))
    wanted = ("docker.io", "nftables", "xfsprogs")
    assert ("apt-get", "install", "-y", "--no-remove", *wanted) in with_no_engine.calls


def test_no_pairing_code_off_a_terminal():
    def never():
        raise AssertionError("made a code")

    url = "https://host.tail.ts.net"
    lines = host.connect_lines(url, "root", "host", False, never)
    assert "--pair" not in lines
    assert 'run "sudo hostbox pair --host=." on the host for a code' in lines
    on_terminal = host.connect_lines(url, "root", "host", True, lambda: "ABCD2345")
    assert f"hostbox connect {url} --pair ABCD2345" in on_terminal
    ssh = host.connect_lines(None, "ann", "10.0.0.2", True, never)
    assert ssh.splitlines()[0] == "hostbox connect ssh://ann@10.0.0.2"
    assert "hostbox host expose" in ssh
    # The line under it is run there, or here as root: the shell here holds no token.
    assert ssh.splitlines()[1] == (
        "then: hostbox token create laptop, or on this host: "
        "sudo hostbox token create laptop"
    )
    for printed in (lines, on_terminal):
        then = "then, on this host: sudo hostbox token create laptop"
        assert printed.splitlines()[-1] == then
    assert "<" not in lines + on_terminal + ssh


def serving(calls):
    def serve(config):
        calls.append(config)
        with config.open("a") as file:
            file.write('\n[server]\nallowed_hosts = ["box.tail.ts.net"]\n')

    return serve


def test_install_runs_no_tailscale_command_by_default(box, machine, release):
    calls = []
    exposing = replace(box, expose=serving(calls))
    tailnet = replace(FACTS, tailscale_running=True)
    assert host.install(exposing, release, tailnet).url is None
    assert calls == [] and not [c for c in machine.calls if c[0] == "tailscale"]
    assert "[server]" not in (machine.root / "etc/hostbox/config.toml").read_text()


def test_expose_flag_serves_and_allows_the_name(box, machine, release):
    calls = []
    exposing = replace(box, expose=serving(calls))
    tailnet = replace(FACTS, tailscale_running=True)
    asked = Options(expose=True)
    done = host.install(exposing, release, tailnet, asked)
    assert done.url == "https://box.tail.ts.net"
    before = tree(machine.root)
    assert host.install(exposing, release, tailnet, asked).changed == ()
    assert len(calls) == 1 and tree(machine.root) == before


def test_rerun_keeps_an_exposure_the_owner_made(box, machine, release):
    host.install(box, release, FACTS)
    config = machine.root / "etc/hostbox/config.toml"
    with config.open("a") as file:
        file.write('\n[server]\nallowed_hosts = ["box.tail.ts.net"]\n')
    calls = []
    done = host.install(replace(box, expose=serving(calls)), release, FACTS)
    assert done.url == "https://box.tail.ts.net" and calls == []
    assert allowed(config) == ["box.tail.ts.net"]


def test_status_says_what_is_installed(box, machine, release):
    assert host.status(box) is None
    done = host.install(box, release, FACTS)
    found = host.status(box)
    assert found["version"] == "0.1.0" and found["hostboxd"]
    assert found["installId"] == done.install_id
    assert found["isolation"] == done.statement


def status_of(box, monkeypatch, capsys, *flags):
    monkeypatch.setattr("hostbox.cli.host.target", lambda: box)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: FACTS)
    assert main(["host", "status", *flags]) == 0
    return capsys.readouterr().out


def test_host_status_says_the_pool_in_a_sentence(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    saved = saved_pool(config["pool"], config["limits"])
    lines = status_of(box, monkeypatch, capsys).splitlines()
    assert lines[1] == f"Pool: {pool_line(saved)}."
    assert lines[1].startswith("Pool: up to 22 machines at once, ")


def test_host_status_json_keeps_the_pool_as_numbers(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    found = json.loads(status_of(box, monkeypatch, capsys, "--json"))
    assert found.pop("poolMemory")["short_mib"] == 0
    assert found == host.status(box)
    assert found["pool"]["max_instances"] == 22


@pytest.mark.parametrize("config", ["not = [toml\n", "[pool]\nmax_instances = 1\n"])
def test_host_status_without_a_saved_pool_says_so(
    config, box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    (machine.root / "etc/hostbox/config.toml").write_text(config)
    lines = status_of(box, monkeypatch, capsys).splitlines()
    assert lines[1] == "Pool: not in the config."


def test_template_install_checks_the_manifest_checksum(box, machine, release):
    host.install(box, release, FACTS)
    kept = machine.root / "opt/hostbox/0.1.0/release"
    manifest = json.loads((kept / "manifest.json").read_text())
    extra = {"version": "bbbbbbbbbbbb", "file": "templates/extra.tar", "sha256": "0"}
    manifest["templates"]["extra"] = extra
    (kept / "manifest.json").write_text(json.dumps(manifest))
    (kept / "templates/extra.tar").write_bytes(b"not what was published")
    machine.calls = []
    with pytest.raises(Refused, match="does not match"):
        host.add_named_template(box, "extra")
    assert machine.calls == []
    assert not (machine.root / "var/lib/hostbox/templates/extra").exists()
    extra["sha256"] = sha256(kept / "templates/extra.tar")
    (kept / "manifest.json").write_text(json.dumps(manifest))
    host.add_named_template(box, "extra")
    assert (machine.root / "var/lib/hostbox/templates/extra/bbbbbbbbbbbb").is_file()


def test_template_install_puts_back_the_tag_a_build_names(box, machine, release):
    host.install(box, release, FACTS)
    tag = ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:aaaaaaaaaaaa")
    machine.calls = []
    host.add_named_template(box, "base")
    machine.images.discard(tag[-1])
    host.add_named_template(box, "base")
    assert tag in machine.calls
    assert not [call for call in machine.calls if call[:2] == ("docker", "load")]


def test_template_install_needs_an_install(box):
    with pytest.raises(Refused, match="not installed"):
        host.add_named_template(box, "base")


def allowed(config):
    return tomllib.loads(config.read_text())["server"]["allowed_hosts"]


def no_machines():
    pass


def bystanders(root):
    made = (
        "etc/systemd/system/other.service", "etc/nftables.conf",
        "usr/local/bin/other", "opt/other/file", "etc/sysctl.d/10-other.conf",
    )  # fmt: skip
    for name in made:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("not hostbox's")
    return [root / name for name in made]


def test_uninstall_keeps_data(box, machine, release):
    done = host.install(box, release, FACTS)
    root = machine.root
    others = bystanders(root)
    stopped = []
    kept = host.uninstall(box, lambda: stopped.append(True), "host")
    assert stopped == [True]
    assert all(path.read_text() == "not hostbox's" for path in others)
    for gone in (
        "etc/systemd/system/hostboxd.service", "etc/systemd/system/hostbox.slice",
        "etc/hostbox/firewall.nft", "etc/sysctl.d/90-hostbox.conf",
        "opt/hostbox", "usr/local/bin/hostbox",
    ):  # fmt: skip
        assert not (root / gone).exists()
    assert (root / "var/lib/hostbox/hostbox.sqlite3").is_file()
    assert (root / "etc/hostbox/token").is_file()
    assert kept == [str(root / "var/lib/hostbox"), str(root / "etc/hostbox")]
    assert ("nft", "delete", "table", "inet", "hostbox") in machine.calls
    assert host.install(box, release, FACTS).install_id == done.install_id


def test_purge_needs_the_hostname(box, machine, release):
    done = host.install(box, release, FACTS)
    root = machine.root
    others = bystanders(root)
    before = tree(root)
    machine.calls = []
    for wrong in (None, "another"):
        with pytest.raises(Refused, match="host-1"):
            host.uninstall(box, no_machines, "host-1", True, wrong)
    assert tree(root) == before and machine.calls == []
    host.uninstall(box, no_machines, "host-1", True, "host-1")
    assert not (root / "var/lib/hostbox").exists()
    assert not (root / "etc/hostbox").exists()
    assert all(path.read_text() == "not hostbox's" for path in others)
    label = f"label=hostbox.install={done.install_id}"
    assert ("docker", "volume", "ls", "-q", "--filter", label) in machine.calls
    removing = [" ".join(c) for c in machine.calls if c[0] in ("apt-get", "dnf")]
    assert removing == []
    untag, image = "hostbox-template-base:aaaaaaaaaaaa", "aaaaaaaaaaaa"
    removed = [c[2] for c in machine.calls if c[:2] == ("docker", "rmi")]
    assert removed[-2:] == [untag, image]


@pytest.mark.parametrize("purge", [False, True])
def test_uninstall_removes_nothing_while_hostboxd_runs(box, machine, release, purge):
    host.install(box, release, FACTS)
    before = tree(machine.root)

    def stuck(argv):
        if tuple(argv[:2]) == ("systemctl", "stop"):
            raise Failed("stop timed out")
        return machine(argv)

    machine.calls = []
    with pytest.raises(Failed, match="still runs"):
        host.uninstall(replace(box, run=stuck), no_machines, "host", purge, "host")
    assert machine.running and tree(machine.root) == before
    assert not [call for call in machine.calls if "disable" in call]


def test_uninstall_believes_the_pid_lock_over_systemd(box, machine, release):
    host.install(box, release, FACTS)
    pid_file = machine.root / "run/hostbox/hostboxd.pid"
    pid_file.parent.mkdir(parents=True)
    held = hold(pid_file)
    before = {p: v for p, v in tree(machine.root).items() if p != pid_file}
    with pytest.raises(Failed, match="still runs"):
        host.uninstall(box, no_machines, "host", True, "host")
    assert held is not None
    assert {p: v for p, v in tree(machine.root).items() if p != pid_file} == before


def test_uninstall_removes_the_record_of_an_unfinished_upgrade(box, machine, release):
    host.install(box, release, FACTS)
    record = {"from": "0.1.0", "to": "0.2.0"}
    (machine.root / host.UPGRADING.lstrip("/")).write_text(json.dumps(record))
    host.uninstall(box, no_machines, "host")
    assert host.unfinished(box) is None


def foreign(root, name):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("existing client")
    return path


@pytest.mark.parametrize(
    "name",
    [
        "usr/local/bin/hostbox",
        "etc/systemd/system/hostboxd.service",
        "etc/systemd/system/hostbox.slice",
        "etc/sysctl.d/90-hostbox.conf",
    ],
)
def test_install_refuses_a_file_it_did_not_make(box, machine, release, name):
    path = foreign(machine.root, name)
    before = tree(machine.root)
    with pytest.raises(Refused, match=str(path)):
        host.install(box, release, FACTS)
    assert tree(machine.root) == before and machine.calls == []


@pytest.mark.parametrize(
    "points_at", ["/home/me/.local/bin/hostbox", "/nowhere/hostbox"]
)
def test_install_refuses_a_link_it_did_not_make(box, machine, release, points_at):
    link = machine.root / "usr/local/bin/hostbox"
    link.parent.mkdir(parents=True)
    link.symlink_to(points_at)
    with pytest.raises(Refused, match=str(link)):
        host.install(box, release, FACTS)
    assert link.readlink() == Path(points_at) and machine.calls == []


def in_opt(root, kind):
    opt = root / "opt/hostbox"
    opt.parent.mkdir(parents=True, exist_ok=True)
    if kind == "file":
        opt.write_text("theirs")
    elif kind == "link":
        (root / "elsewhere").mkdir()
        opt.symlink_to(root / "elsewhere")
    elif kind == "empty folder":
        opt.mkdir()
    elif kind == "folder":
        opt.mkdir()
        (opt / "app.conf").write_text("theirs")
    elif kind == "version folder":
        (opt / "0.1.0").mkdir(parents=True)
        (opt / "0.1.0/data").write_text("theirs")
    return opt


@pytest.mark.parametrize(
    "kind", ["file", "link", "empty folder", "folder", "version folder"]
)
def test_install_refuses_an_opt_hostbox_it_did_not_make(box, machine, release, kind):
    opt = in_opt(machine.root, kind)
    before = tree(machine.root)
    with pytest.raises(Refused, match=str(opt)):
        host.install(box, release, FACTS)
    assert tree(machine.root) == before and machine.calls == []


def test_a_first_install_that_died_unpacking_can_run_again(box, machine, release):
    def dying(argv):
        if str(argv[0]).endswith("/uv") and argv[1] == "pip":
            raise Failed("no space left on device")
        return machine(argv)

    with pytest.raises(Failed):
        host.install(replace(box, run=dying), release, FACTS)
    assert host.install(box, release, FACTS).install_id


@pytest.mark.parametrize("name", ["app.conf", "backup", "9.9.9"])
def test_uninstall_refuses_what_it_did_not_make_in_opt(box, machine, release, name):
    host.install(box, release, FACTS)
    stray = foreign(machine.root, f"opt/hostbox/{name}/theirs")
    machine.calls = []
    before = tree(machine.root)
    with pytest.raises(Refused, match=str(stray.parent)):
        host.uninstall(box, no_machines, "host")
    assert tree(machine.root) == before and machine.changing() == []


def test_uninstall_leaves_a_foreign_opt_hostbox_alone(box, machine):
    opt = in_opt(machine.root, "folder")
    with pytest.raises(Refused, match=str(opt)):
        host.uninstall(box, no_machines, "host")
    assert (opt / "app.conf").read_text() == "theirs"


def test_uninstall_refuses_before_it_stops_a_machine(box, machine, release):
    host.install(box, release, FACTS)
    foreign(machine.root, "opt/hostbox/app.conf")

    def stops():
        raise AssertionError("a machine was stopped")

    with pytest.raises(Refused):
        host.uninstall(box, stops, "host")


def test_uninstall_removes_only_the_tailscale_entry_it_made(box, machine, release):
    host.install(box, release, FACTS)
    machine.calls = []
    host.uninstall(box, no_machines, "host")
    assert not [call for call in machine.calls if call[0] == "tailscale"]


def test_resize_changes_the_pool_only_when_confirmed(box, machine, release):
    host.install(box, release, FACTS)
    config = machine.root / "etc/hostbox/config.toml"
    before = config.read_text()
    smaller = replace(FACTS, mem_available_mib=6000)
    assert host.resize(box, smaller, lambda old, new: False) is False
    assert config.read_text() == before
    seen = []
    assert host.resize(box, smaller, lambda old, new: seen.append((old, new)) or True)
    pool = tomllib.loads(config.read_text())["pool"]
    assert pool["mem_budget_mib"] == seen[0][1].mem_budget_mib < 11776
    assert seen[0][0].mem_budget_mib == 11776
    assert ("systemctl", "restart", "hostboxd") in machine.calls
    wanted = f"MemoryMax={seen[0][1].slice_memory_max_mib}M"
    parts = [part for call in machine.calls for part in call]
    assert wanted in parts and "AllowedCPUs=0-6" in parts


def test_a_missing_install_id_comes_back_from_the_database(box, machine, release):
    done = host.install(box, release, FACTS)
    (machine.root / "etc/hostbox/install_id").unlink()
    assert host.install(box, release, FACTS).install_id == done.install_id


def test_a_broken_config_is_repaired(box, machine, release):
    host.install(box, release, FACTS)
    config = machine.root / "etc/hostbox/config.toml"
    wanted = config.read_text()
    config.write_text(f"{MARK}not = = toml")
    host.install(box, release, FACTS)
    assert config.read_text() == wanted


def test_purge_removes_every_holder_wherever_it_was_made(box, machine, release):
    host.install(box, release, FACTS)
    ours = (machine.root / "etc/hostbox/install_id").read_text().strip()
    machine.containers.add(f"hostbox-hold-{ours}-shop-cccccccccccc")
    machine.owners[f"hostbox-hold-{ours}-shop-cccccccccccc"] = ours
    host.uninstall(box, no_machines, "host", True, "host")
    assert machine.containers == set()
    assert ("docker", "rmi", "aaaaaaaaaaaa") in machine.calls


def test_purge_stops_with_no_install_id(box, machine, release):
    host.install(box, release, FACTS)
    (machine.root / "etc/hostbox/install_id").unlink()
    machine.calls = []
    with pytest.raises(Refused, match="no install id"):
        host.uninstall(box, no_machines, "host", True, "host")
    assert machine.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ("host", "uninstall"),
        ("host", "resize", "--yes"),
        ("host", "upgrade", "--rollback"),
        ("template", "install", "base"),
    ],
)
def test_a_change_to_the_host_needs_root_before_it_starts(argv, monkeypatch, capsys):
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)
    assert main(list(argv)) == 1
    assert "try sudo" in capsys.readouterr().err


MAC_VM = replace(
    FACTS, mem_total_mib=3904, mem_available_mib=3383, cpus=4, disk_free_gib=25
)


def test_a_dedicated_host_sizes_from_its_whole_disk_and_keeps_the_rule(
    box, machine, release, tmp_path
):
    host.install(box, release, MAC_VM, Options(dedicated=True))
    path = machine.root / "etc/hostbox/config.toml"
    config, before = tomllib.loads(path.read_text()), path.read_text()
    assert config["pool"]["dedicated"] is True
    assert config["pool"]["max_instances"] == 4
    assert config["limits"]["disk_budget_gib"] == 15
    host.install(box, release, MAC_VM)
    host.install(box, release, MAC_VM, Options(resize=True))
    assert path.read_text() == before
    host.upgrade(box, release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb"), MAC_VM)
    assert tomllib.loads(path.read_text())["pool"] == config["pool"]


@pytest.mark.parametrize("purge", [False, True], ids=["uninstall", "purge"])
def test_no_holder_can_run_once_uninstall_is_done(box, machine, release, purge):
    """While `hostboxd` runs, a pass between any two commands starts a stopped holder;
    the engine's restart starts one with `unless-stopped` no `docker stop` stopped."""
    done = host.install(box, release, FACTS)
    holder = f"hostbox-hold-{done.install_id}-base-{'a' * 12}"
    machine.containers.add(holder)
    machine.owners[holder] = done.install_id
    held = {"now": "running"}  # with `unless-stopped`: armed until a `docker stop`

    def run(argv):
        if machine.running and held["now"] == "exited":
            held["now"] = "running"  # a holder pass
        if argv[:3] == ("docker", "ps", "-q") and held["now"] == "running":
            return holder
        if argv[:2] in (("docker", "stop"), ("docker", "rm")) and holder in argv:
            held["now"] = "exited" if argv[1] == "stop" else "removed"
        return machine(argv)

    host.uninstall(replace(box, run=run), lambda: None, "host", purge, "host")
    assert held["now"] == ("removed" if purge else "exited")
