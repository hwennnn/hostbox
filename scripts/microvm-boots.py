#!/usr/bin/env python3
"""As root: microvm-boots.py kvm|hostbox LOG [ROOT] [options]. Runs guests one by one.

kvm runs a guest of three instructions to an MMIO exit, with ioctls alone, on arm64.
hostbox goes through the Firecracker runtime: ensure_disk, ensure_instance, one exec,
destroy_instance, remove_disk. ROOT holds templates/ as the kvm suite's rig makes them.
Before each guest one line of host counters is appended to LOG and synced, so the line
before a host's death survives it.
"""

import argparse
import asyncio
import ctypes
import fcntl
import json
import mmap
import os
import struct
import time
from pathlib import Path

from hostbox.runtime import base
from hostbox.runtime.firecracker import SLICE, FirecrackerRuntime

MEMINFO = ("MemAvailable", "Slab", "SUnreclaim", "PageTables", "KernelStack")
KVM = Path("/sys/kernel/debug/kvm")


def count(path: Path, pattern: str = "*") -> int:
    return len(list(path.glob(pattern))) if path.exists() else 0


def sample(number: int, kmsg: int) -> dict:
    rows = [line.split() for line in Path("/proc/meminfo").read_text().splitlines()]
    memory = {row[0].rstrip(":"): int(row[1]) for row in rows}
    with open("/proc/vmallocinfo") as info:
        vmalloc = sum(int(line.split()[1]) for line in info)
    last = ""
    while True:
        try:
            last = os.read(kmsg, 8192).decode(errors="replace").strip()
        except BlockingIOError:
            break
        except BrokenPipeError:
            continue
    net = Path("/sys/class/net")
    return {
        "boot": number,
        "time": round(time.time(), 3),
        **{name: memory[name] for name in MEMINFO},
        "vmalloc": vmalloc,
        "files": int(Path("/proc/sys/fs/file-nr").read_text().split()[0]),
        "taps": sum((path / "tun_flags").exists() for path in net.iterdir()),
        "netns": count(Path("/var/run/netns")),
        "loops": count(Path("/sys/block"), "loop*/loop/backing_file"),
        "cgroups": count(SLICE, "*/"),
        "uids": count(Path("/run/hostbox/uids")),
        "fds": count(Path("/proc/self/fd")),
        "threads": count(Path("/proc/self/task")),
        "processes": count(Path("/proc"), "[0-9]*"),
        "kvm_vms": count(KVM, "*-*"),
        "dmesg": last,
    }


class Bare:
    """KVM alone: one vCPU runs x0 = 0x20000000; str x0, [x0] from 64 KiB."""

    CODE = struct.pack("<3I", 0xD2A40000, 0xF9000000, 0x14000000)
    PC = 0x6030000000100040  # KVM_REG_ARM64 | SIZE_U64 | ARM_CORE | regs.pc

    def __init__(self, args):
        self.kvm = os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC)
        self.vms: dict[int, tuple[int, int, mmap.mmap]] = {}

    async def boot(self, number: int) -> None:
        vm = fcntl.ioctl(self.kvm, 0xAE01, 0)  # KVM_CREATE_VM
        memory = mmap.mmap(-1, 0x10000)
        memory[: len(self.CODE)] = self.CODE
        address = ctypes.addressof(ctypes.c_char.from_buffer(memory))
        region = struct.pack("<IIQQQ", 0, 0, 0x80000000, 0x10000, address)
        fcntl.ioctl(vm, 0x4020AE46, region)  # KVM_SET_USER_MEMORY_REGION
        vcpu = fcntl.ioctl(vm, 0xAE41, 0)  # KVM_CREATE_VCPU
        self.vms[number] = (vm, vcpu, memory)
        init = bytearray(32)
        fcntl.ioctl(vm, 0x8020AEAF, init)  # KVM_ARM_PREFERRED_TARGET
        fcntl.ioctl(vcpu, 0x4020AEAE, bytes(init))  # KVM_ARM_VCPU_INIT
        pc = ctypes.c_uint64(0x80000000)
        one_reg = struct.pack("<QQ", self.PC, ctypes.addressof(pc))
        fcntl.ioctl(vcpu, 0x4010AEAC, one_reg)  # KVM_SET_ONE_REG
        size = fcntl.ioctl(self.kvm, 0xAE04, 0)  # KVM_GET_VCPU_MMAP_SIZE
        with mmap.mmap(vcpu, size) as state:
            fcntl.ioctl(vcpu, 0xAE80, 0)  # KVM_RUN
            (reason,) = struct.unpack_from("<I", state, 8)  # kvm_run.exit_reason
        if reason != 6:  # KVM_EXIT_MMIO: a guest that never ran is no guest run
            raise RuntimeError(f"guest {number}: KVM_RUN ended with exit {reason}")

    async def end(self, number: int) -> None:
        if made := self.vms.pop(number, None):
            os.close(made[1])
            os.close(made[0])


class Hostbox:
    def __init__(self, args):
        SLICE.mkdir(exist_ok=True)
        (SLICE / "cgroup.subtree_control").write_text("+memory +pids +cpu")
        rootfs = next((args.root / "templates").glob("base-*.ext4"))
        self.digest = "sha256:" + rootfs.stem.removeprefix("base-")
        self.runtime = FirecrackerRuntime(f"boots-{os.getpid()}", args.root)
        self.args = args

    def spec(self, number: int, restore: bool = False) -> base.InstanceSpec:
        sizes = (self.args.vcpus, self.args.mem, base.NoNetwork(), {}, restore)
        return base.InstanceSpec(
            f"i-{number}", f"m-{number}", "boots", "run", self.digest, *sizes
        )

    async def exec(self, number: int) -> None:
        argv = ["true"]
        run = await self.runtime.exec(
            f"i-{number}", base.ExecSpec(argv, "/", {}, None, "agent", 60)
        )
        if (status := await run.wait()).exit_code:
            raise RuntimeError(f"guest {number}: exec ended {status}")

    async def boot(self, number: int) -> None:
        await self.runtime.ensure_disk(f"m-{number}", 1, None)
        await self.runtime.ensure_instance(self.spec(number))
        await self.exec(number)
        if self.args.suspend:
            await self.runtime.suspend_instance(f"i-{number}")
            await self.runtime.destroy_instance(f"i-{number}")
            await self.runtime.ensure_instance(self.spec(number, restore=True))
            await self.exec(number)

    async def end(self, number: int) -> None:
        await self.runtime.destroy_instance(f"i-{number}")
        await self.runtime.remove_disk(f"m-{number}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("kvm", "hostbox"))
    parser.add_argument("log", type=Path)
    parser.add_argument("root", type=Path, nargs="?")
    parser.add_argument("--boots", type=int, default=150)
    parser.add_argument("--mem", type=int, default=128)
    parser.add_argument("--vcpus", type=int, default=1)
    parser.add_argument("--pause", type=float, default=0, help="seconds between")
    parser.add_argument("--keep", type=int, default=0, help="guests kept alive")
    parser.add_argument("--suspend", action="store_true", help="and restore each")
    args = parser.parse_args()
    sized = (args.mem, args.vcpus, args.suspend) != (128, 1, False)
    if args.mode == "kvm" and sized:
        parser.error("kvm runs one bare vCPU: --mem, --vcpus, --suspend need hostbox")
    driver = (Bare if args.mode == "kvm" else Hostbox)(args)
    kmsg = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
    os.lseek(kmsg, 0, os.SEEK_END)
    alive: list[int] = []
    with open(args.log, "a") as log:

        def append(row: dict) -> None:
            log.write(json.dumps(row, default=str) + "\n")
            log.flush()
            os.fsync(log.fileno())

        append({"start": vars(args)})
        try:
            for number in range(1, args.boots + 1):
                append(sample(number, kmsg))
                alive.append(number)
                await driver.boot(number)
                while len(alive) > args.keep:
                    await driver.end(alive.pop(0))
                await asyncio.sleep(args.pause)
        finally:
            for number in alive:
                await driver.end(number)
        append(sample(0, kmsg) | {"survived": args.boots})


if __name__ == "__main__":
    asyncio.run(main())
