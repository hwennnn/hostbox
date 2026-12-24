import codecs
import json
import sys
from datetime import datetime
from uuid import uuid4

from hostbox.cli import acting
from hostbox.cli.terminal import inert, legible
from hostbox.client.client import Client, HostboxError, made_here


def show(args, value: object, text: str) -> None:
    print(json.dumps(value, indent=2) if args.json else legible(text))


PIPED = 2**20  # what the API takes as exec's stdin, and more than any JSON body's value


def piped_text(refusal: str, line: bool = False) -> str:
    """Stdin's bytes as UTF-8, whatever the locale, or a refusal before any request:
    read in pieces, so input that is not text, or is too long, is refused where that
    shows and the rest is never read."""
    decoder, text, size = codecs.getincrementaldecoder("utf-8")(), [], 0
    try:
        while piece := _piece(line):
            if (size := size + len(piece)) > PIPED:
                why = "input from stdin is over 1 MiB; hostbox push sends a file"
                raise HostboxError(made_here("too_large", why, False), 413)
            text.append(decoder.decode(piece))
            if line and piece.endswith(b"\n"):
                break
        text.append(decoder.decode(b"", final=True))
    except UnicodeDecodeError:
        raise HostboxError(made_here("bad_request", refusal, False), 400) from None
    return "".join(text)


def _piece(line: bool) -> bytes:
    pipe = sys.stdin.buffer
    return pipe.readline(2**16) if line else pipe.read(2**16)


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


QUIET_SECONDS = 2
QUEUED = (
    "hostbox: no room yet{}, so this waits in the queue. Free capacity on the "
    "same host to let it proceed. Ctrl-C leaves this queued"
)


def settled(client: Client, answer: dict) -> dict:
    """What an accepted operation ends as. One still in the queue after 2 seconds says
    so once, on stderr, since it can wait for as long as other machines run."""
    if "machineId" not in answer:
        return answer
    operation = client.wait(answer, QUIET_SECONDS)
    if operation["state"] == "queued":
        try:
            room = f" ({pool_line(client.pool())})"
        except HostboxError:  # a token of one machine may not read the pool
            room = ""
        print(QUEUED.format(room), file=sys.stderr)
    return client.settle(operation)


def pool_line(state: dict) -> str:
    slots = state["slots"]
    return (
        f"{slots['held']} of {slots['maxInstances']} slots, "
        f"{slots['memReservedMiB']} of {slots['memBudgetMiB']} MiB, and "
        f"{slots['vcpusReserved']} of {slots['vcpuBudget']} vCPUs are held"
    )


def report(client: Client, args, answer: dict) -> dict:
    final = answer if getattr(args, "no_wait", False) else settled(client, answer)
    if "machineId" in final:
        show(args, final, inert(f"{final['type']} {final['id']} {final['state']}"))
    else:
        show(args, final, inert(f"{final['name']} {final['state']}"))
    return final


def create(client: Client, args) -> None:
    final = report(client, args, client.create(create_body(args)))
    if args.disk_gib is not None or args.snapshot is not None:
        return
    if args.no_wait:  # the accepted machine holds its size already
        final = client.machine(final["machineId"])
    disk = final.get("spec", {}).get("persistentDiskGiB", 5)
    if disk < 5:
        print(f"hostbox: its disk is {disk} GiB, under the default 5 GiB, since that "
              "is what the disk budget still holds", file=sys.stderr)  # fmt: skip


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


OLDER = (
    "(older): a newer version of its template is on this host, and the machine "
    "keeps the one it was made from; hostbox doctor says how to move one."
)


def marked(machine: dict) -> str:
    return template(machine) + (" (older)" if older(machine) else "")


def older(machine: dict) -> bool:
    return bool(machine["template"].get("newerVersion"))


ALL = "lists every machine"


def every_machine(client: Client, host: str | None) -> str:
    """How the owner lists every machine, from where this ran."""
    if client.sent == "env":
        return f"a token of scope all in HOSTBOX_TOKEN, or sudo hostbox ls there, {ALL}"
    if way := acting.as_owner(client, host):
        return f"{way} {ALL}{acting.sudo(client)}"
    return f"sudo hostbox ls on the host {ALL}"


def ls(client: Client, args) -> None:
    last: dict = {}
    machines = client.machines(args.state, args.meta or (), last)
    rows = [("NAME", "STATE", "TEMPLATE", "VCPUS", "MEM MIB", "DISK GIB", "ID")]
    rows += [
        (m["name"], m["state"], marked(m), str(m["spec"]["vcpus"]),
         str(m["spec"]["memMiB"]), str(m["spec"]["persistentDiskGiB"]), m["id"])
        for m in machines
    ]  # fmt: skip
    text = table(rows) if machines else "No machines. Run hostbox create to make one."
    if any(older(m) for m in machines):
        text += "\n\n" + legible(OLDER)
    # An own token sees only what it made, and the host says so on the list.
    said, owner = "", client.sent == "owner" or (client.token or "").startswith("hbo_")
    if last.get("scope") == "own":
        how = every_machine(client, getattr(args, "chosen", None))
        said = f"This token lists only the machines it made: {how}."
    elif "scope" not in last and not owner:
        said = "This host does not say whether this token sees every machine: "
        said += "hostbox host upgrade there brings one that does."
    if said and not machines:
        text += " " + said
    elif said and not args.json:
        print(legible(said), file=sys.stderr)
    shown = {"machines": machines} | {k: last[k] for k in ("scope",) if k in last}
    show(args, shown, text)


def idle(m: dict) -> str:
    if m["idleAction"] == "none":
        return "never acts on idle"
    return f"{m['idleAction']} after {m['idleAfterSeconds']} seconds"


REBOOT = {True: "starts again", False: "stays stopped"}


def utc(stamp: str) -> str:
    return f"{datetime.fromisoformat(stamp):%Y-%m-%d %H:%M:%S} UTC"


def last_error(m: dict) -> tuple[str | None, str | None]:
    """When and what, and whether the machine runs again since. Every code but
    disk_over_limit says why it left running or did not reach it."""
    error = m["lastError"]
    if not error:
        return None, None
    when = f"{utc(error['at'])}: " if error["at"] else ""
    said = f"{when}{error['message']} ({error['code']})"
    if m["state"] != "running" or error["code"] == "disk_over_limit":
        return said, None
    began = m["runStartedAt"] and f" at {utc(m['runStartedAt'])}"
    return said, f"started again{began or ''}, and running now"


def describe(m: dict) -> str:
    spec, (error, since) = m["spec"], last_error(m)
    labels = " ".join(f"{key}={value}" for key, value in m["metadata"].items())
    egress = m.get("egress") or {}
    facts = {
        "name": m["name"], "id": m["id"], "state": m["state"],
        "operation": m["operationId"], "template": template(m),
        "size": f"{spec['vcpus']} vCPU, {spec['memMiB']} MiB, "
                f"{spec['persistentDiskGiB']} GiB disk",
        "priority": m["priority"],
        "idle": idle(m),
        "max run": f"{m['maxRunMinutes']} minutes",
        "after a reboot": REBOOT.get(m.get("startOnBoot")),
        "egress": egress.get("mode") == "allowlist"
                  and " ".join(("allowlist", *egress["hosts"])),
        "delete at": m["deleteAt"],
        "metadata": labels,
        "last error": error, "since then": since,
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
    print(f"Delete {inert(what)} for good? [y/N] ", end="", file=sys.stderr, flush=True)
    said = input()
    return said.strip().lower() in ("y", "yes")


def rm(client: Client, args) -> int:
    """Each machine named is read before the first goes, so a name mistyped in the
    middle leaves them all."""
    names = list(dict.fromkeys(args.machine))
    ids = dict.fromkeys(client.machine(name)["id"] for name in names)
    disks = "its disk" if len(ids) == 1 else "their disks"
    if not confirmed(args, f"{', '.join(names)} and {disks}"):
        print("Nothing was deleted.", file=sys.stderr)
        return 1
    aggregate = args.json and len(args.machine) > 1
    results = []
    for identity in ids:
        try:
            answer = client.delete(identity, confirm=identity)
            if aggregate:
                results.append(settled(client, answer))
            else:
                report(client, args, answer)
        except HostboxError as error:
            if not aggregate:
                raise
            from hostbox.cli.main import exit_code

            results.append({"id": identity, "error": error.error})
            show(args, results, "")
            return exit_code(error)
    if aggregate:
        show(args, results, "")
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
    text = table(rows) if snapshots else (
        "No snapshots. Make one of a stopped machine: "
        "hostbox snapshot save MACHINE --name NAME"
    )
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
    body = settings(args)
    if args.allow or args.disallow:
        machine = hosts_set(client, args, body)
    else:
        machine = client.update(args.machine, body)
    if "egress" in body and machine["operationId"]:
        client.wait(client.request("GET", f"/v1/operations/{machine['operationId']}"))
        machine = client.machine(machine["id"])
    for host in set(args.disallow or ()) & set(machine["egress"]["hosts"]):
        print(inert(f"{host} stays: the template's list names it"), file=sys.stderr)
    show(args, machine, describe(machine))


def hosts_set(client: Client, args, body: dict, tries: int = 5) -> dict:
    """The machine's hosts as read, with --allow added and --disallow taken out,
    sent only while its revision is the one read, so no other write is lost."""
    while True:
        read = client.machine(args.machine)
        gone, hosts = set(args.disallow or ()), read["egress"]["hosts"]
        hosts = [h for h in (*hosts, *(args.allow or ())) if h not in gone]
        body["egress"] = {"mode": "allowlist", "hosts": list(dict.fromkeys(hosts))}
        try:
            return client.update(read["id"], body, revision=read["revision"])
        except HostboxError as error:
            tries -= 1
            if not (tries and error.message.startswith("If-Match")):
                raise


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


def orphan_lines(orphans: dict, held: dict[str, int] | None = None) -> list[str]:
    from hostbox.cli.template import size  # it imports this module
    return [
        f"orphan {kind.removesuffix('s')} {name}"
        + (f" ({size(held[name])})" if held and name in held else "")
        for kind, names in orphans.items() for name in names
    ]  # fmt: skip


def gc(client: Client, args) -> None:
    yes = args.yes
    kinds = (yes and args.disks, yes and args.snapshots, yes and args.templates)
    answer = client.gc(*kinds)
    removed = answer["removed"]
    gone = [
        f"removed {kind.removesuffix('s')} {name}"
        for kind in ("disks", "snapshots") for name in removed[kind]
    ] + freed(removed["templates"])  # fmt: skip
    gone += staying(client, answer, None) if kinds[2] else []
    orphans = [x for x in answer["kept"] if "version" not in x]
    gone += [f"kept {x['id']}: {x['reason']}" for x in orphans]
    left = orphan_lines(answer["orphans"], answer.get("orphanBytes"))
    hint = ["Nothing removed: name --disks, --snapshots, or --templates, and --yes."]
    lines = gone + left + (hint if left and not gone else [])
    show(args, answer, "\n".join(map(inert, lines)) or "No orphans.")


def freed(templates: list[dict]) -> list[str]:
    """Each root removed, and the space it gave back."""
    lines = [
        f"removed template {x['id']} {x['version']} ({x['bytes'] / 2**20:.0f} MiB)"
        for x in templates
    ]  # fmt: skip
    total = sum(x["bytes"] for x in templates) / 2**30
    return lines + [f"That gave back {total:.2f} GiB."] * bool(templates)


def counted(n: int, what: str) -> str:
    return f"{n} {what}{'s' * (n != 1)}"


def staying(client: Client, answer: dict, ids: list[str] | None) -> list[str]:
    """Each older version a removal left, and why: the runtime's reason, or what
    names it, which the listing counts. Each id's newest is listed last."""
    kept = [x for x in answer.get("kept", []) if "version" in x]
    said = [f"Kept template {x['id']} {x['version']}: {x['reason']}." for x in kept]
    try:  # what was removed is said all the same
        listed = client.request("GET", "/v1/templates")["templates"]
    except (HostboxError, OSError):
        listed = []
    newest = {x["id"]: x["version"] for x in listed}
    for x in listed:
        if (ids is not None and x["id"] not in ids) or newest[x["id"]] == x["version"]:
            continue
        if (x["id"], x["version"]) in {(k["id"], k["version"]) for k in kept}:
            continue
        why = f"used by {counted(x['machines'], 'machine')}, " + counted(
            x["snapshots"], "snapshot"
        )
        if not x["machines"] + x["snapshots"]:
            why = "only an upgrade removes a version of base" * (x["id"] == "base")
        said += [f"Kept template {x['id']} {x['version']}: {why}."] * bool(why)
    return said


def drain(client: Client, args) -> None:
    host = client.drain(args.resume)
    said = "Draining: running machines are stopping, and nothing new starts."
    show(args, host, said if host["draining"] else "The drain has ended.")
