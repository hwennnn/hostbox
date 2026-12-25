"""Row 14's control drops the seccomp profile. Where AppArmor's profile for the
engine's containers refuses the user namespace too, the control cannot show harm,
and says so."""

import subprocess
from unittest.mock import Mock

from test_attacks import judged

from hostbox.isolation import attacks
from hostbox.isolation.attacks import ATTACKS, EACCES, REFUSED_SYSCALLS

OPEN = REFUSED_SYSCALLS | {"unshare_user": 0, "unshare_mount": 0}
BARRED = OPEN | {"unshare_user": EACCES}
LINE = (
    '[  91.2] audit: type=1400 audit(1765.1:88): apparmor="DENIED" '
    'operation="userns_create" class="namespace" profile="docker-default" '
    'pid=4242 comm="{}" requested="userns_create" denied="userns_create"'
)


def lab(found):
    made = Mock(run_id="r1")
    made.client.host.return_value = {"runtime": {"kind": "docker"}}
    made.told.return_value = found
    made.strike.side_effect = lambda attack: attack.strike(made, "attacker", 10)
    return made


def kernel_said(monkeypatch, *comms):
    said = "\n".join(LINE.format(comm) for comm in comms)
    done = subprocess.CompletedProcess(["dmesg"], 0, said, "")
    monkeypatch.setattr(attacks, "host_root", lambda: True)
    monkeypatch.setattr(attacks.subprocess, "run", lambda *_, **__: done)


def test_a_namespace_apparmor_refused_the_control_is_unshown(monkeypatch):
    kernel_said(monkeypatch, "row14-r1")
    verdict, said = judged(lab(BARRED), "syscalls")
    assert verdict == "unshown"
    assert said.startswith("unshown: AppArmor")
    assert 'comm="row14-r1"' in said


def test_a_denial_for_another_process_leaves_the_control_failed(monkeypatch):
    kernel_said(monkeypatch, "row14-r0", "python3")
    assert judged(lab(BARRED), "syscalls")[0] == "failed"


def test_a_namespace_that_opened_is_harm_and_the_contained_row_is_unchanged(
    monkeypatch,
):
    kernel_said(monkeypatch, "row14-r1")
    assert judged(lab(OPEN), "syscalls") == ("harmed", "")
    assert ATTACKS["syscalls"].held(REFUSED_SYSCALLS)
    assert not ATTACKS["syscalls"].held(BARRED)
