"""The upgrade rehearsal checks the slice's limits on both runtimes, as the kernel
enforces them."""

import subprocess
from pathlib import Path

import pytest

from hostbox.host.recall import cpu_set

SCRIPT = Path(__file__).parents[2] / "scripts/installed-upgrade.sh"
GIB = 1024 * 1048576
# 110 percent of a 5120 MiB budget, as the installer writes it.
CAP = 5120 * 11 // 10 * 1048576
HELPERS = f"""eval "$(sed '/^case "\\${{1:-}}" in/,$d' {SCRIPT})"\n"""
MEMORY = "PASS the slice enforces MemoryMax 110 percent of the config's 5120 MiB"
CPUS = "the slice enforces the config's CPUs 0-2"


def limits(tmp_path, runtime, kernel_max, unit="0-2", shown="0-2", kernel="0-2",
           body="slice_limits"):
    # A vcpu_budget of 24 is 3 CPUs at 8 vCPUs a CPU: 0-2.
    (tmp_path / "config.toml").write_text(
        "runtime = 1\nmem_budget_mib = 5120\nvcpu_budget = 24\n"
    )
    (tmp_path / "memory.max").write_text(f"{kernel_max}\n")
    if kernel is not None:
        (tmp_path / "cpuset.cpus").write_text(f"{kernel}\n")
    shell = f"""{HELPERS}
runtime={runtime} cgroup={tmp_path} config={tmp_path}/config.toml
sudo() {{ "$@"; }}
systemctl() {{
    case "$*" in
    "show -p MemoryMax --value hostbox.slice") echo {CAP} ;;
    "show -p AllowedCPUs --value hostbox.slice") echo '{shown}' ;;
    "cat hostbox.slice") printf 'MemoryMax={CAP}\\nAllowedCPUs={unit}\\n' ;;
    esac
}}
{body}
echo "fails $fails"
"""
    done = subprocess.run(["bash", "-c", shell], capture_output=True, text=True)
    assert done.returncode == 0 and not done.stderr, done.stderr
    return done.stdout.splitlines()


# An id naming docker would leave the case out of a bare run, as a marker does.
@pytest.mark.parametrize(
    "runtime", ["firecracker", "docker"], ids=["microvm", "engine"]
)
def test_the_slice_holds_what_the_config_gives(tmp_path, runtime):
    assert limits(tmp_path, runtime, CAP) == [MEMORY, f"PASS {CPUS}", "fails 0"]


def test_a_running_slice_on_another_memory_max_fails(tmp_path):
    said = limits(tmp_path, "firecracker", 4 * GIB)
    assert said[0] == (
        "FAIL the slice enforces MemoryMax 110 percent of the config's 5120 MiB: "
        f"unit {CAP}, kernel {4 * GIB}"
    )
    assert said[-1] == "fails 1"


@pytest.mark.parametrize(
    ("unit", "shown", "kernel"),
    [("0-2", "0,1,2", "0-2"), ("0,1-2", "0-2", "0-1,2"), ("0-2", "0-2", " 0-2\t")],
)
def test_other_spellings_of_the_same_cpus_pass(tmp_path, unit, shown, kernel):
    said = limits(tmp_path, "firecracker", CAP, unit, shown, kernel)
    assert said == [MEMORY, f"PASS {CPUS}", "fails 0"]


@pytest.mark.parametrize(
    ("unit", "shown", "kernel", "named"),
    [
        ("0-2", "0-2", "0-7", "kernel 0-7"),
        ("0-2", "0-2", "", "kernel that cannot be read"),
        ("0-2", "0-2", None, "kernel that cannot be read"),
        ("0-2", "0-2", "0-a", "kernel that cannot be read"),
        ("0-1", "0-2", "0-2", "unit 0-1"),
        ("0-2", "0-3", "0-2", "systemd 0-3"),
    ],
)
def test_a_slice_on_other_cpus_fails_naming_both(tmp_path, unit, shown, kernel, named):
    said = limits(tmp_path, "firecracker", CAP, unit, shown, kernel)
    assert names_other_cpus(said, named), said


def names_other_cpus(said, named):
    failed = said[1].startswith(f"FAIL {CPUS}: ") and said[-1] == "fails 1"
    return failed and named in said[1]


def test_a_check_that_always_passes_fails_these_tests(tmp_path):
    passes = f'check "{MEMORY[5:]}" ok; check "{CPUS}" ok'
    always = f"slice_limits() {{ {passes}; }}; slice_limits"
    said = limits(tmp_path, "firecracker", CAP, kernel="0-7", body=always)
    assert said == [MEMORY, f"PASS {CPUS}", "fails 0"]
    assert not names_other_cpus(said, "kernel 0-7")


@pytest.mark.parametrize(
    "listed",
    ["0", "0-0", "0-2", "0,1,2", "2,0-1", "0-1,4-5", "3-1", "", "a", "0-", ",0",
     "0,,1", "12345", "0-9999", "1-1,1"],
)
def test_the_cpu_lists_read_as_doctor_reads_them(listed):
    shell = f"{HELPERS}cpu_set '{listed}'"
    done = subprocess.run(["bash", "-c", shell], capture_output=True, text=True)
    known = cpu_set(listed)
    read = "none" if known is None else ",".join(map(str, sorted(known)))
    assert done.stdout.strip() == read, listed
