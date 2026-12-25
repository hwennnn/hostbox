"""Check that the release kernel boots and the guest agent answers."""

import asyncio
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO

from hostbox.host.release import Release, sha256
from hostbox.runtime import agent_client as wire
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.firecracker import BOOT_ARGS
from hostbox.runtime.huge_pages import asked

SECONDS = 10
EXEC = {"argv": ["true"], "cwd": "/", "env": {}, "user": "init", "timeout_seconds": 5}


def failure(release: Release) -> str | None:
    """The test microVM: the release's kernel boots its base rootfs, unjailed, and the
    agent answers one exec over vsock. It says why not, or None."""
    path = {name: release.folder / entry["file"] for name, entry in release.vm.items()}
    for name in ("firecracker", "jailer", "kernel", "rootfs"):
        if not path[name].is_file():
            return f"the release has no {name} at {release.vm[name]['file']}"
        if sha256(path[name]) != release.vm[name]["sha256"]:
            return f"{release.vm[name]['file']} does not match the release manifest"
    with TemporaryDirectory(prefix="hostbox-boot-") as folder:
        config = Path(folder) / "vm.json"
        config.write_text(json.dumps({
            "boot-source": {
                "kernel_image_path": str(path["kernel"]),
                "boot_args": BOOT_ARGS.read_text().strip(),
            },
            "drives": [{
                "drive_id": "rootfs", "path_on_host": str(path["rootfs"]),
                "is_root_device": True, "is_read_only": True,
            }],
            "machine-config": {"vcpu_count": 1, "mem_size_mib": 256, **asked(256)},
            "vsock": {"guest_cid": 3, "uds_path": f"{folder}/v.sock"},
        }))  # fmt: skip
        argv = [str(path["firecracker"]), "--no-api", "--config-file", str(config)]
        log, quiet = (Path(folder) / "log").open("w+"), subprocess.DEVNULL
        try:
            vm = subprocess.Popen(argv, stdin=quiet, stdout=log, stderr=log)
        except OSError as why:
            log.close()
            return f"firecracker did not start: {why.strerror or why}"
        with log, vm:
            try:
                answered = answer(Path(folder) / "v.sock", vm)
                code = asyncio.run(asyncio.wait_for(answered, SECONDS))
            except TimeoutError:
                late = f"it did not answer one exec within {SECONDS} seconds"
                return printed(late, vm, log)
            except (OSError, RuntimeUnavailable) as why:
                return printed(str(why), vm, log)
            finally:
                vm.kill()
    return None if code == 0 else f"its exec exited {code}"


def printed(why: str, vm: subprocess.Popen, log: IO[str]) -> str:
    """The reason, and the last lines firecracker wrote before it was stopped."""
    vm.kill()
    vm.wait()
    log.seek(0)
    return " / ".join([why, *log.read().strip().splitlines()[-2:]])


async def answer(socket: Path, vm: subprocess.Popen) -> int:
    while vm.poll() is None:
        try:
            reader, writer = await asyncio.open_unix_connection(socket)
        except OSError:
            await asyncio.sleep(0.05)
            continue
        writer.write(b"CONNECT 52\n")
        if (await reader.readline()).startswith(b"OK"):
            writer.write(wire.frame(wire.EXEC, json.dumps(EXEC).encode()))
            writer.write(wire.frame(wire.STDIN))
            while (frame := await wire.read_frame(reader))[0] != wire.EXIT:
                pass
            return wire.parse_exit(frame[1]).exit_code
        writer.close()
        await asyncio.sleep(0.05)
    raise RuntimeUnavailable(f"firecracker exited {vm.returncode}")
