import json
import sys
from uuid import uuid4

from hostbox.cli.terminal import inert, legible
from hostbox.client.client import Client, HostboxError


def show(args, value: object, text: str) -> None:
    print(json.dumps(value, indent=2) if args.json else legible(text))


def given(**fields: object) -> dict:
    return {k: v for k, v in fields.items() if v is not None and v is not False}


def settings(args) -> dict:
    return given(
        name=args.name, priority=args.priority, idleAction=args.idle,
        idleAfterSeconds=args.idle_after, maxRunMinutes=args.max_run,
        deleteAfterSeconds=args.delete_after, metadata=args.meta and dict(args.meta),
    ) | ({} if args.start_on_boot is None else {"startOnBoot": args.start_on_boot})


def create_body(args) -> dict:
    mode = args.egress or ("allowlist" if args.allow else None)
    egress = mode and given(mode=mode, hosts=args.allow)
    return settings(args) | given(
        templateId=args.template, snapshotId=args.snapshot, vcpus=args.vcpus,
        memMiB=args.mem_mib, persistentDiskGiB=args.disk_gib,
        desiredState="stopped" if args.stopped else None, egress=egress,
        secrets=args.secret, env=args.env and dict(args.env), failFast=args.fail_fast,
    )  # fmt: skip


def report(client: Client, args, answer: dict) -> None:
    final = answer if getattr(args, "no_wait", False) else client.settle(answer)
    if "machineId" in final:
        show(args, final, inert(f"{final['type']} {final['id']} {final['state']}"))
    else:
        show(args, final, inert(f"{final['name']} {final['state']}"))


WIDER = (
    "; a token of scope all may: make one with hostbox token create NAME --all, "
    "then run this again with HOSTBOX_TOKEN set to it"
)


def create(client: Client, args) -> None:
    try:
        answer = client.create(create_body(args))
    except HostboxError as error:
        if error.code != "permission_denied" or not (args.secret or args.allow):
            raise
        # The same words whatever was named, so they tell an own token nothing.
        host = getattr(args, "chosen", None)
        said = error.message + WIDER + (f" and HOSTBOX_HOST={host}" if host else "")
        error.message = error.error["message"] = said
        raise
    report(client, args, answer)


def table(given: list[tuple[str, ...]]) -> str:
    rows = [tuple(map(inert, row)) for row in given]
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        for row in rows
    ]
    return "\n".join(line.rstrip() for line in lines)


def template(machine: dict) -> str:
    return f"{machine['template']['id']}@{machine['template']['version']}"


def ls(client: Client, args) -> None:
    machines = client.machines(args.state, args.meta or ())
    rows = [("NAME", "STATE", "TEMPLATE", "VCPUS", "MEM MIB", "DISK GIB", "ID")]
    rows += [
        (m["name"], m["state"], template(m), str(m["spec"]["vcpus"]),
         str(m["spec"]["memMiB"]), str(m["spec"]["persistentDiskGiB"]), m["id"])
        for m in machines
    ]  # fmt: skip
    text = table(rows) if machines else "No machines. Run hostbox create to make one."
    show(args, {"machines": machines}, text)


def idle(m: dict) -> str:
    if m["idleAction"] == "none":
        return "never acts on idle"
    return f"{m['idleAction']} after {m['idleAfterSeconds']} seconds"


REBOOT = {True: "starts again", False: "stays stopped"}


def describe(m: dict) -> str:
    spec, error = m["spec"], m["lastError"]
    labels = " ".join(f"{key}={value}" for key, value in m["metadata"].items())
    facts = {
        "name": m["name"], "id": m["id"], "state": m["state"],
        "operation": m["operationId"], "template": template(m),
        "size": f"{spec['vcpus']} vCPU, {spec['memMiB']} MiB, "
                f"{spec['persistentDiskGiB']} GiB disk",
        "priority": m["priority"],
        "idle": idle(m),
        "max run": f"{m['maxRunMinutes']} minutes",
        "after a reboot": REBOOT.get(m.get("startOnBoot")),
        "delete at": m["deleteAt"],
        "metadata": labels,
        "last error": error and f"{error['code']}: {error['message']}",
    }  # fmt: skip
    return table([(f"{key}:", value) for key, value in facts.items() if value])


def get(client: Client, args) -> None:
    machine = client.machine(args.machine)
    show(args, machine, describe(machine))


def action(name: str):
    def run(client: Client, args) -> None:
        report(client, args, client.act(args.machine, name))

    return run


def confirmed(args, what: str) -> bool:
    if args.yes:
        return True
    if not sys.stdin.isatty():
        args.parser.error("rm needs --yes when stdin is not a terminal")
    said = input(f"Delete {inert(what)} for good? [y/N] ")
    return said.strip().lower() in ("y", "yes")


def rm(client: Client, args) -> int:
    if not confirmed(args, f"{args.machine} and its disk"):
        print("Nothing was deleted.", file=sys.stderr)
        return 1
    report(client, args, client.delete(args.machine, confirm=args.machine))
    return 0


def saved(client: Client, machine: str, name: str) -> str:
    answer = client.save_snapshot(machine, name)
    client.settle(answer)
    return answer["snapshotId"]


def snapshot_save(client: Client, args) -> None:
    made = client.snapshot(saved(client, args.machine, args.name))
    show(args, made, inert(f"{made['name']} {made['state']}"))


def snapshot_ls(client: Client, args) -> None:
    snapshots = client.snapshots()
    rows = [("NAME", "STATE", "TEMPLATE", "BYTES", "MACHINE", "ID")]
    rows += [
        (s["name"], s["state"], template(s), str(s["sizeBytes"]), s["machineId"],
         s["id"])
        for s in snapshots
    ]  # fmt: skip
    text = table(rows) if snapshots else "No snapshots. Run hostbox snapshot save."
    show(args, {"snapshots": snapshots}, text)


def snapshot_rm(client: Client, args) -> int:
    if not confirmed(args, args.snapshot):
        print("Nothing was deleted.", file=sys.stderr)
        return 1
    answer = client.delete_snapshot(args.snapshot, confirm=args.snapshot)
    show(args, answer, f"{args.snapshot} deleted")
    return 0


def fork(client: Client, args) -> None:
    source = client.machine(args.machine)
    id = saved(client, source["id"], f"fork-{uuid4().hex[:8]}")
    try:
        body = source["spec"] | {"name": args.name, "snapshotId": id}
        report(client, args, client.create(body))
    finally:
        client.delete_snapshot(id, confirm=id)


def set_(client: Client, args) -> None:
    machine = client.update(args.machine, settings(args))
    show(args, machine, describe(machine))


def reap(client: Client, args) -> None:
    answer = client.reap()
    lines = [
        f"{action['type']} {action['machineId']} ({action['trigger']})"
        for action in answer["reaper"]["actions"]
    ]
    found = answer["reconciler"]
    lines += [f"{x['repair']} {x['machineId']}" for x in found["repairs"]]
    lines += orphan_lines(found["orphans"])
    lines += [f"foreign {x['kind']} {x['name']}" for x in found["foreign"]]
    show(args, answer, "\n".join(map(inert, lines)) or "Nothing to reap.")


def orphan_lines(orphans: dict) -> list[str]:
    return [
        f"orphan {kind.removesuffix('s')} {name}"
        for kind, names in orphans.items() for name in names
    ]  # fmt: skip


def gc(client: Client, args) -> None:
    answer = client.gc(args.yes and args.disks, args.yes and args.snapshots)
    gone = [
        f"removed {kind.removesuffix('s')} {name}"
        for kind, names in answer["removed"].items() for name in names
    ]  # fmt: skip
    left = orphan_lines(answer["orphans"])
    hint = ["Nothing removed: name --disks or --snapshots, and pass --yes."]
    lines = gone + left + (hint if left and not gone else [])
    show(args, answer, "\n".join(map(inert, lines)) or "No orphans.")


def drain(client: Client, args) -> None:
    host = client.drain(args.resume)
    said = "Draining: running machines are stopping, and nothing new starts."
    show(args, host, said if host["draining"] else "The drain has ended.")
