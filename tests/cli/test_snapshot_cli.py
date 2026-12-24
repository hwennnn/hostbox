import json


def stopped_with_a_file(hostbox, name="t", *flags):
    assert hostbox("create", "--name", name, *flags).returncode == 0
    wrote = hostbox("exec", name, "echo first > /data/file")
    assert wrote.returncode == 0, wrote.stderr
    assert hostbox("stop", name).returncode == 0


def test_save_ls_rm(hostbox):
    stopped_with_a_file(hostbox)
    saved = hostbox("snapshot", "save", "t", "--name", "s")
    assert (saved.returncode, saved.stdout.split()) == (0, ["s", "ready"])
    listed = hostbox("snapshot", "ls")
    assert listed.stdout.splitlines()[0].split()[:2] == ["NAME", "STATE"]
    assert listed.stdout.splitlines()[1].split()[:2] == ["s", "ready"]
    rows = json.loads(hostbox("snapshot", "ls", "--json").stdout)["snapshots"]
    assert [row["name"] for row in rows] == ["s"]
    assert hostbox("create", "--name", "c", "--snapshot", "s").returncode == 0
    assert hostbox("exec", "c", "cat /data/file").stdout == "first\n"
    assert hostbox("snapshot", "rm", "s").returncode == 2
    gone = hostbox("snapshot", "rm", "s", "--yes")
    assert (gone.returncode, gone.stdout.split()) == (0, ["s", "deleted"])
    assert "snapshot save MACHINE --name NAME" in hostbox("snapshot", "ls").stdout
    assert hostbox("snapshot", "rm", "s", "--yes").returncode == 4


def test_a_running_machine_is_refused(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    refused = hostbox("snapshot", "save", "t", "--name", "s")
    assert refused.returncode == 1
    assert "stop it first" in refused.stderr
    assert hostbox("fork", "t", "--name", "t2").returncode == 1
    assert "No snapshots" in hostbox("snapshot", "ls").stdout


def test_fork_copies_the_disk_and_keeps_no_snapshot(hostbox):
    stopped_with_a_file(hostbox, "t", "--disk-gib", "7", "--vcpus", "2")
    forked = hostbox("fork", "t", "--name", "t2")
    assert (forked.returncode, forked.stdout.split()) == (0, ["t2", "running"])
    assert hostbox("exec", "t2", "cat /data/file").stdout == "first\n"
    made = json.loads(hostbox("get", "t2", "--json").stdout)
    source = json.loads(hostbox("get", "t", "--json").stdout)
    assert made["spec"] == source["spec"]
    assert made["template"] == source["template"]
    assert "No snapshots" in hostbox("snapshot", "ls").stdout


def test_a_fork_that_is_refused_leaves_no_snapshot(hostbox):
    stopped_with_a_file(hostbox)
    assert hostbox("fork", "t", "--name", "t").returncode == 1
    assert "No snapshots" in hostbox("snapshot", "ls").stdout


def test_a_create_from_a_snapshot_keeps_its_disk_size(hostbox):
    stopped_with_a_file(hostbox, "t", "--disk-gib", "7")
    assert hostbox("snapshot", "save", "t", "--name", "s").returncode == 0
    assert hostbox("create", "--name", "c", "--snapshot", "s").returncode == 0
    made = json.loads(hostbox("get", "c", "--json").stdout)
    assert made["spec"]["persistentDiskGiB"] == 7
    small = hostbox("create", "--name", "d", "--snapshot", "s", "--disk-gib", "6")
    assert small.returncode == 2
    assert "--disk-gib" in small.stderr
