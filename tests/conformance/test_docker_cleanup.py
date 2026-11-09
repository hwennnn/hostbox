import subprocess

from docker_rig import DockerRun


def commands(monkeypatch):
    issued = []
    monkeypatch.setattr(subprocess, "run", lambda line, **_: issued.append(line))
    return issued


def test_a_run_that_made_nothing_removes_nothing(monkeypatch):
    issued = commands(monkeypatch)
    DockerRun().clean()
    assert issued == []


def test_cleanup_names_only_the_labels_of_this_run(monkeypatch):
    issued = commands(monkeypatch)
    run, other = DockerRun(), DockerRun()
    ours, theirs = run().install_id, run("theirs").install_id
    assert {ours, theirs}.isdisjoint({other().install_id, other("theirs").install_id})
    run.clean()
    assert len(issued) == 6
    assert ours in issued[0] and theirs in issued[1]
    assert ours in issued[2] and theirs in issued[3]
    assert ours in issued[4] and theirs in issued[5]
    assert all("docker ps" in line for line in issued[:2])
    assert "hostbox.install=ours " not in " ".join(issued)
    assert "hostbox.install=theirs " not in " ".join(issued)
