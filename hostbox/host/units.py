"""Render service units and system settings for the selected pool."""

from collections.abc import Sequence

from hostbox.host.plan import Pool, SharedKernel, VirtualMachine

REFUSED = 78
MARK = "# Made by hostbox. Running the installer again rewrites this file.\n"
GUEST_INTERFACES = "hostbox-*"
FIREWALL_PATH = "/etc/hostbox/firewall.nft"
GUEST_SLICE = "hostbox.slice"
# Where `systemctl set-property` keeps what it sets, which outranks the unit.
PINS = tuple(f"/{d}/systemd/system.control/{GUEST_SLICE}.d" for d in ("run", "etc"))
PINNED = ("MemoryMax", "AllowedCPUs")
DISK_POOL = "/var/lib/hostbox"
DIRTY_BYTES = 64 * 2**20
DIRTY_BACKGROUND_BYTES = 16 * 2**20
DIRTY = (
    "dirty_bytes", "dirty_background_bytes", "dirty_ratio", "dirty_background_ratio"
)  # fmt: skip
JAIL_CONTROLLERS = (
    'ExecStartPre=/bin/sh -c \'echo "+memory +pids +cpu" > '
    "/sys/fs/cgroup/hostbox.slice/cgroup.subtree_control'\n"
)
CAPS = ("CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_NET_ADMIN")
JAILER_CAPS = (
    "CAP_CHOWN", "CAP_KILL", "CAP_MKNOD", "CAP_SETGID", "CAP_SETPCAP",
    "CAP_SETUID", "CAP_SYS_ADMIN", "CAP_SYS_CHROOT", "CAP_SYS_PTRACE",
)  # fmt: skip
SHARED_KERNEL = """\
RestrictNamespaces=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
"""
JAILER = """\
RestrictNamespaces=mnt net pid
DeviceAllow=/dev/kvm rw
DeviceAllow=/dev/net/tun rw
"""

SERVICE = """\
[Unit]
Description=hostbox daemon
Wants=hostbox.slice
After=hostbox.slice network.target nftables.service docker.service
RequiresMountsFor=/var/lib/hostbox

[Service]
Environment=HOSTBOX_CONFIG_DIR=/etc/hostbox
Environment=HOSTBOX_DATA_DIR=/var/lib/hostbox
Environment=HOSTBOX_RUN_DIR=/run/hostbox
ExecStartPre=+/usr/sbin/nft -f {firewall}
{jail_controllers}ExecStart=/usr/local/bin/hostbox up
KillMode=process
Restart=on-failure
RestartSec=2
RestartPreventExitStatus={refused}
RuntimeDirectory={run_directories}
RuntimeDirectoryPreserve=yes
ProtectHome=yes
ProtectSystem=strict
NoNewPrivileges=yes
PrivateTmp=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectClock=yes
RestrictSUIDSGID=yes
LockPersonality=yes
SystemCallArchitectures=native
CapabilityBoundingSet={caps}
SystemCallFilter=@system-service{syscalls}
SystemCallErrorNumber=EPERM
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
{runtime_sandbox}ProtectProc=invisible
DevicePolicy=closed
MemoryDenyWriteExecute=yes
RestrictRealtime=yes
UMask=0077
ReadWritePaths=/var/lib/hostbox {writable_run}

[Install]
WantedBy=multi-user.target
"""

SLICE = """\
[Unit]
Description=hostbox guests

[Slice]
MemoryMax={memory_max_mib}M
MemorySwapMax=0
AllowedCPUs=0-{last_cpu}
{cpu_weight}"""

FIREWALL = """\
table inet hostbox {{}}
delete table inet hostbox
table inet hostbox {{
    chain input {{
        type filter hook input priority filter; policy accept;
        iifname "{guests}" drop
    }}
    chain forward {{
        type filter hook forward priority filter; policy accept;
        iifname "{guests}" ip daddr 169.254.0.0/16 drop
        iifname "{guests}" ct status dnat drop
    }}
}}
"""


CONFIG = """\
runtime = "{kind}"
{docker_limits}
[pool]
max_instances = {max_instances}
mem_budget_mib = {mem_budget_mib}
vcpu_budget = {vcpu_budget}
{dedicated}{dirty}{chosen}
[limits]
max_machine_mem_mib = {max_machine_mem_mib}
disk_budget_gib = {disk_budget_gib}
"""


def dirty_file(on: bool, replaced: Sequence[int] | None) -> str:
    """The dirty limits, and in a comment the running values they replaced."""
    limits = f"vm.dirty_bytes = {DIRTY_BYTES}\n"
    limits += f"vm.dirty_background_bytes = {DIRTY_BACKGROUND_BYTES}\n"
    if not replaced:
        return limits * on
    pairs = " ".join(f"{name}={v}" for name, v in zip(DIRTY, replaced, strict=True))
    return f"# replaced: {pairs}\n" + limits * on


def render_units(
    pool: Pool,
    wall: VirtualMachine | SharedKernel,
    disk_limit: bool = False,
    dirty_limits: bool = True,
    replaced: Sequence[int] | None = None,
    held: bool | None = None,
) -> dict[str, str]:
    jailed = JAIL_CONTROLLERS if isinstance(wall, VirtualMachine) else ""
    caps, syscalls = CAPS, " quotactl" if disk_limit else ""
    caps += ("CAP_SYS_ADMIN",) if disk_limit else ()
    if jailed:
        caps, syscalls = CAPS + JAILER_CAPS, " @mount seccomp"
    run_directories = ("hostbox", "netns") if jailed else ("hostbox",)
    docker = f'cgroup_parent = "{GUEST_SLICE}"\n'
    docker += f'disk_pool = "{DISK_POOL}"\n' if disk_limit else ""
    own = {
        "dedicated": "dedicated = true\n" * pool.dedicated,
        "dirty": "dirty_limits = false\n" * (not dirty_limits)
        + ("" if held is None else f"writes_held = {str(held).lower()}\n"),
        "chosen": f"mem_mib = {pool.mem_budget_mib}\n" * pool.mem_chosen,
    }
    files = {
        "/etc/hostbox/config.toml": CONFIG.format(
            kind=wall.kind, docker_limits="" if jailed else docker, **vars(pool) | own
        ),
        "/etc/systemd/system/hostboxd.service": SERVICE.format(
            firewall=FIREWALL_PATH, jail_controllers=jailed, refused=REFUSED,
            run_directories=" ".join(run_directories),
            writable_run=" ".join(f"/run/{name}" for name in run_directories),
            caps=" ".join(caps), syscalls=syscalls,
            runtime_sandbox=JAILER if jailed else SHARED_KERNEL,
        ),  # fmt: skip
        "/etc/systemd/system/hostbox.slice": SLICE.format(
            memory_max_mib=pool.slice_memory_max_mib,
            last_cpu=pool.slice_cpus - 1,
            cpu_weight="CPUWeight=100\n" * bool(jailed),
        ),
        FIREWALL_PATH: FIREWALL.format(guests=GUEST_INTERFACES),
        "/etc/sysctl.d/90-hostbox.conf": dirty_file(dirty_limits, replaced),
    }
    return {path: f"{MARK}{text}" for path, text in files.items()}
