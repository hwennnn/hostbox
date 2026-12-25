import os
import re
from datetime import datetime
from html import escape
from pathlib import Path

HERE = Path(__file__).parent
CSS, SCRIPT = (HERE / "pool.css").read_text(), (HERE / "pool.js").read_text()
PARTS = re.split(r"<!-- ([a-z]+) -->\n", (HERE / "pool.html").read_text())[1:]
T = {name: text.strip() for name, text in zip(PARTS[::2], PARTS[1::2], strict=True)}
POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
)
FRAMING = f"{POLICY}; frame-src 'self'"
SCRIPTS = {name: (HERE / name).read_text() for name in ("screen.js", "rfb.js")}
BOUNDARY = {"vm": "virtual machine", "shared_kernel": "shared kernel"}
HELD = {"owner": "Run this on the computer that holds it; until then its owner "
        "verbs ask for sudo."}
REACH = {"local": "this computer", "tailnet": "tailnet", "public": "public"}
DOT = {"running": "g", "queued": "v", "suspended": "b", "stopped": "", "error": "r"}
REAP = (
    "Stop what is idle or past its run time, and delete what is past its date, now "
    "rather than at the next check"
)
DRAIN = "Before an upgrade or a reboot: stop every machine, and start none until Resume"
ORDER = {"error": 0, "running": 1, "suspended": 3, "stopped": 3}
NONE = '<span class="muted">–</span>'
DAY, WEEK = 86400, 7 * 86400
AT_REST = ("stopped", "suspended", "error")


def shell(hostname: str, body: str, about: str = "", counts: str = "") -> str:
    name = escape(hostname)
    return T["page"].format(
        name=name, css=CSS, about=about, counts=counts, body=body, script=SCRIPT
    )


def watching(socket: str = "") -> str:
    """The viewer's policy: only hostboxd's own scripts, and only its screen,
    framed by no page but hostboxd's own machine page."""
    policy = POLICY.replace("script-src 'unsafe-inline'", "script-src 'self'")
    policy = policy.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
    return policy.replace("connect-src 'self'", f"connect-src 'self' {socket}".strip())


def screen(name: str, id: str, framed: bool = False) -> str:
    """The viewer; framed in its machine page, whose strip already names it."""
    crumb = "" if framed else T["crumb"].format(name=escape(name))
    return T["screen"].format(
        name=escape(name), id=escape(id), css=CSS, crumb=crumb,
        framed=" inset" * framed,
    )  # fmt: skip


def signin(hostname: str) -> str:
    """The installed service is root's, and so is the token `hostbox pair` reads there,
    unless the computer it is typed on holds the owner's credential, as a Mac does."""
    how = T["ashost" if os.geteuid() == 0 else "asself"]
    return shell(hostname, T["signin"].format(name=escape(hostname), how=how))


def short(seconds: float) -> str:
    s = int(max(seconds, 0))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d{h}h" if d else f"{h}h{m}m" if h else f"{m}m" if m else f"{s}s"


def until(at: str | None, now: datetime) -> float | None:
    return at and (datetime.fromisoformat(at) - now).total_seconds()


def when(at: str | None, now: datetime, ahead=False, never=NONE, ago="") -> str:
    """Relative in the cell, absolute on hover."""
    if at is None:
        return never
    then = datetime.fromisoformat(at)
    gap = short((then - now if ahead else now - then).total_seconds())
    shown = f"in {gap}" if ahead else f"{gap}{ago}"
    return f'<span title="{then:%Y-%m-%d %H:%M:%S}">{shown}</span>'


def act(
    label: str, do: str, cls: str = "act", title: str = "", **data: str | None
) -> str:  # fmt: skip
    """A control: pool.js sends `do`, after asking `ask` on the page if given.
    `again` marks one whose request may be sent twice with no more effect: a
    stop replays its key, and a revoked token makes nothing new to stop."""
    data.setdefault("yes", label)
    more = "".join(f' data-{k}="{escape(v)}"' for k, v in data.items() if v)
    more += f' title="{escape(title)}"' if title else ""
    return f'<button class="{cls}" data-do="{do}"{more}>{escape(label)}</button>'


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' * (n != 1)}"


def named(id: str) -> str:
    """A figure's id has its own prefix, so no figure takes a table's id."""
    return f' id="f-{id}"' if id else ""


def kv(label: str, value, bad: bool = False, id: str = "") -> str:
    lit = "bad" if bad else ""
    return T["kv"].format(label=label, value=value, lit=lit, id=named(id))


def counts(pool: dict) -> str:
    machines, queue = pool["machines"], pool["queue"]
    shown = (
        (machines["running"], "run", ""),
        (queue["interactive"] + queue["batch"], "queued", "s-hide"),
        (machines["suspended"], "susp", "s-hide"),
        (machines["stopped"], "stop", "s-hide"),
        (machines["error"], "err", ""),
    )  # fmt: skip
    lit = lambda n, word: ("err" if word == "err" else "on") if n else ""  # noqa: E731
    pills = [
        T["count"].format(n=n, word=word, hide=hide, lit=lit(n, word))
        for n, word, hide in shown
    ]  # fmt: skip
    rest = '<i class="s-hide">·</i>'.join(pills[1:])
    return f'<div class="pills" data-live>{pills[0]}<i>·</i>{rest}</div>'



def bar(m: dict) -> str:
    share = (m["memMiB"] or 0) / m["spec"]["memMiB"]
    hot = "hot" if share > 0.9 else ""
    return f'<i class="{hot}" style="width:{min(share, 1) * 100:.0f}%"></i>'


def figures(host: dict, pool: dict, tokens: list, machines: list, now) -> str:
    slots, queue, disk = pool["slots"], pool["queue"], pool["disk"]
    orphans, violations = pool["orphans"]["instances24h"], pool["invariantViolations"]
    held = [m for m in machines if m["slotHeld"]]
    lines = [
        T["slot"].format(empty="", name=escape(m["name"]), bar=bar(m),
                         mem=f'{m["memMiB"] or 0} / {m["spec"]["memMiB"]} MiB')
        for m in held
    ] + [T["slot"].format(empty="empty", name="free", mem="–", bar="")] * (
        slots["maxInstances"] - len(held))  # fmt: skip
    used = min(100, round(100 * disk["usedGiB"] / disk["budgetGiB"]))
    free = max(0.0, disk["budgetGiB"] - disk["usedGiB"])
    waiting = queue["interactive"] + queue["batch"]
    busy = [m for m in held if m["cpu"] is not None]
    hot = max(busy, key=lambda m: m["cpu"], default=None)
    alive = [t for t in tokens if live(t, now)]
    soon = [t for t in alive if (until(t["expiresAt"], now) or WEEK) < WEEK]
    mcp, budget = host.get("mcp") or {}, slots["memBudgetMiB"] / 1024
    spark = lambda id, most, unit: T["spark"].format(id=id, most=most, unit=unit)  # noqa: E731
    big = lambda value, unit, sub, id="": T["big"].format(  # noqa: E731
        value=value, unit=unit, sub=sub, id=named(id))
    cards = (
        ("Slots", big(slots["held"], f'/ {slots["maxInstances"]} held',
                      f"{waiting} waiting" if waiting else "none waiting", "held")
         + f'<div class="slots">{"".join(lines)}</div>'),
        ("Memory", big(f'{sum(m["memMiB"] or 0 for m in held) / 1024:.1f}', "GiB",
                       f"in use of {budget:.1f} GiB", "mem")
         + kv("machines", len(held)) + spark("mem", f"{budget:g}", "GiB")),
        ("CPU", big(f'{sum(m["cpu"] for m in busy) / 100:.1f}', "vCPU",
                    f'of {slots["vcpuBudget"]} vCPU', "cpu")
         + kv("hottest", f'{escape(hot["name"])} {hot["cpu"]}%' if hot else "–")
         + spark("cpu", slots["vcpuBudget"], "vCPU")),
        ("Disk pool", big(disk["usedGiB"], "GiB", f'used of {disk["budgetGiB"]} GiB',
                          "disk") + T["disk"].format(used=used, free=f"{free:.1f}")),
        ("Health", kv("queue", waiting, id="queue")
         + kv("oldest wait", short(queue["oldestWaitSeconds"]) if waiting else "–")
         + kv("orphans · 24h", orphans, orphans > 0)
         + kv("invariant violations", violations, violations > 0)),
        ("Reach", kv("reach", REACH.get(mcp.get("reach"), "–"))
         + f'<div class="url">{escape(mcp.get("url", "–"))}</div>'
         + kv("tokens", len(alive), id="tokens") + kv("expiring soon", len(soon))),
    )  # fmt: skip
    return "".join(
        T["card"].format(title=title, body=body, kind=f"k-{title.split()[0].lower()}")
        for title, body in cards
    )


def live(t: dict, now) -> bool:
    return not t["revokedAt"] and (until(t["expiresAt"], now) or 1) > 0


def renewal(t: dict, taken: set[str]) -> str:
    """The CLI command for a token with this one's scope, limit, and lifetime,
    named the lowest `<name>-N` from 2 that is not in `taken`, which it joins.
    An owner credential is made only by connecting its computer again."""
    if t["scope"] == "owner":
        return "hostbox connect ssh://USER@ADDR --owner"
    n = 2
    while (name := f'{t["name"][: 62 - len(str(n))]}-{n}') in taken:
        n += 1
    taken.add(name)
    reach = {"own": f'--max-machines {t["maxMachines"]}', "all": "--all",
             "machine": f'--machine {t["machineId"]}'}[t["scope"]]  # fmt: skip
    made, ends = (datetime.fromisoformat(t[k]) for k in ("createdAt", "expiresAt"))
    days = min(max(round((ends - made).total_seconds() / DAY), 1), 365)
    return f"hostbox token create {name} {reach} --expires {days}d"


def needs(host: dict, pool: dict, tokens: list, machines: list, now) -> str:
    """One item for each thing the owner should act on, and the command for it."""
    taken = {t["name"] for t in tokens if live(t, now)}
    items = [
        ("a", f'{m["name"]} asks for a person', m["asks"]["reason"],
         f'hostbox desktop open {m["name"]}')
        for m in machines if m.get("asks")
    ] + [
        ("r", f'{m["name"]} is in error', (m["lastError"] or {}).get("message", ""),
         f'hostbox rm {m["name"]}')
        for m in machines if m["state"] == "error"
    ] + [
        ("a", f'{t["name"]} expires in {short(until(t["expiresAt"], now))}',
         HELD.get(t["scope"], "Agents holding it are refused once it expires."),
         renewal(t, taken))
        for t in tokens
        if not t["revokedAt"] and 0 < (until(t["expiresAt"], now) or DAY) < DAY
    ]  # fmt: skip
    if (host.get("mcp") or {}).get("reach") == "public":
        why = "Anyone holding a token can reach it: check which are in use."
        items.append(("r", "/mcp is on a public address", why, "hostbox token ls"))
    if host["draining"]:
        why = "New starts are refused and running machines are stopping."
        items.append(("a", "Draining", why, "hostbox admin drain --resume"))
    queue = pool["queue"]
    if waiting := queue["interactive"] + queue["batch"]:
        what = f'{plural(waiting, "machine")} waiting for a slot'
        why = f'The oldest has waited {short(queue["oldestWaitSeconds"])}.'
        items.append(("v", what, why, "hostbox pool"))
    shown = "".join(
        T["need"].format(dot=dot, what=escape(what), why=escape(why),
                         command=escape(command))
        for dot, what, why, command in items
    ) or '<div class="quiet">Nothing needs you.</div>'  # fmt: skip
    return T["needs"].format(n=len(items), items=shown)


def state(m: dict) -> str:
    queued, said = m["queued"], m["state"]
    lit = {"error": "err", "stopped": "dim", "suspended": "dim"}.get(said, "")
    dot = DOT.get("queued" if queued else said, "a pulse")
    said = f"queued #{queued}" if queued else said
    return T["state"].format(lit=lit, dot=dot, state=said)


def machine_row(m: dict, now: datetime) -> str:
    command, code = m["exec"] or (None, None)
    bad = "bad" * (code not in (0, None))
    idle, stops, name = m["idleSince"], m["stopsAt"], m["name"]
    said = "queued" if m["queued"] else m["state"]
    find = escape(f"{name} {m['template']['id']} {said} {m['by']}")
    stop = m["state"] == "running" and act(
        "Stop", f'POST /v1/machines/{m["id"]}/stop', yes=f"Stop {name}",
        ask=f"Stop {name}? Its run ends and its disk stays.", again="1",
    )  # fmt: skip
    row = T["machine"].format(
        id=escape(m["id"]), name=escape(name), find=find, act=stop or "",
        template=escape(m["template"]["id"]),
        state=state(m), mem=m["memMiB"] or NONE, limit=m["spec"]["memMiB"],
        cpu=NONE if m["cpu"] is None else f'{m["cpu"]}%',
        command=f'<code class="cmd">{escape(command)}</code>' if command else NONE,
        exit=NONE if code is None else T["exit"].format(bad=bad, code=code),
        idle=when(idle and idle.isoformat(), now), by=escape(m["by"]),
        stops=when(stops and stops.isoformat(), now, ahead=True),
    )  # fmt: skip
    asks = m.get("asks") and T["asks"].format(
        find=find, id=escape(m["id"]), reason=escape(m["asks"]["reason"]),
        ago=when(m["asks"]["at"], now), name=escape(name),
    )  # fmt: skip
    return row + (asks or "") + error_line(m, find, now)


def error_line(m: dict, find: str, now: datetime) -> str:
    if not m["lastError"]:
        return ""
    past, said = error_said(m, now)
    return T["broken"].format(find=find, past=" past" * past, said=said)


def error_said(m: dict, now: datetime) -> tuple[bool, str]:
    """Why it last left running, and the next step; on a machine running since,
    that it started again, in grey, as a thing of the past."""
    error, name = m["lastError"], escape(m["name"])
    then = {"error": f"run <code>hostbox rm {name}</code>",
            "stopped": f"run <code>hostbox start {name}</code>"}.get(m["state"])
    past = m["state"] == "running" and error["code"] != "disk_over_limit"
    if past:
        began = m["runStartedAt"] and f' {when(m["runStartedAt"], now)} ago'
        then = f"started again{began or ''}, and running now"
    at = error["at"] and when(error["at"], now)
    ago = at and f' <span class="muted ago">{at} ago</span>'
    said = escape(error["message"]) + (ago or "") + (then and f" · {then}" or "")
    return past, f'<code>{escape(error["code"])}</code> {said}'


def machine_page(host: dict, pool: dict, release: str, m: dict, now: datetime) -> str:
    """One machine: why it failed, if it has not run since, first; then its
    screen, which is the viewer itself, so its takeover and hand-back are the
    only controls; or, with no desktop, what it is."""
    name, spec, template = escape(m["name"]), m["spec"], m["template"]
    past, error = error_said(m, now) if m["lastError"] else (False, "")
    if error:
        error = T["failed"].format(past=" past" * past, error=error)
    desktop = m["capabilities"]["desktop"]
    facts = (
        kv("state", state(m)) + kv("template", escape(template["id"]))
        + ("" if desktop else kv("desktop", "none"))
        + kv("version", escape(template["version"] or "–"))
        + kv("memory", f'{spec["memMiB"]} MiB') + kv("vCPU", spec["vcpus"])
        + kv("disk", f'{spec["persistentDiskGiB"]} GiB')
        + kv("egress", escape(m["egress"]["mode"])) + kv("made by", escape(m["by"]))
        + kv("made", when(m["createdAt"], now, ago=" ago"))
    )  # fmt: skip
    if desktop:
        asks = " asks" * bool(m.get("asks"))
        first = T["framed"].format(id=escape(m["id"]), name=name, asks=asks)
        side = T["facts"].format(facts=facts)
    else:
        first, side = T["facts"].format(facts=facts), ""
    first, side = (error + first, side) if error and not past else (first, side + error)
    side = side and f'<aside class="side">{side}</aside>'
    body = T["one"].format(name=name, first=first, side=side, solo=" solo" * (not side))
    return shell(host["hostname"], body, about(host, release), counts(pool))


def token_row(t: dict, machines: dict, made: list, now: datetime) -> str:
    scope, name = t["scope"], t["name"]
    mine = [m for m in made if m["tokenId"] == t["id"]]
    up = [m["name"] for m in mine if m["state"] not in AT_REST]
    revoke = not t["revokedAt"] and act(
        "Revoke", f'DELETE /v1/admin/tokens/{t["id"]}', yes=f"Revoke {name}",
        ask=f"Revoke {name}? Whatever holds it is refused from now on.",
        stops=up and f'Revoke and stop {", ".join(up)}', again="1",
    )  # fmt: skip
    find = escape(f"{name} {scope}")
    if t["machineId"]:
        scope += f" · {escape(machines.get(t['machineId'], t['machineId']))}"
    expires = when(t["expiresAt"], now, True, '<span class="muted">never</span>')
    if t["revokedAt"]:
        expires = '<span class="muted">revoked</span>'
    elif (until(t["expiresAt"], now) or WEEK) < WEEK:
        expires = f'<span class="chip warn">{expires}</span>'
    unused = '<span class="muted">never used</span>'
    used = when(t["lastUsedAt"], now, never=unused, ago=" ago")
    return T["token"].format(
        id=escape(t["id"]), name=escape(name), scope=scope, used=used,
        find=find, act=revoke or "",
        machines=t["machines"], limit=t["maxMachines"], expires=expires,
    )  # fmt: skip


def about(host: dict, release: str) -> str:
    isolation = host["isolation"]
    return T["about"].format(
        statement=escape(isolation["statement"]),
        runtime=escape(host["runtime"]["kind"]),
        word=BOUNDARY.get(isolation["boundary"], escape(isolation["boundary"])),
        release=escape(release),
    )  # fmt: skip


def pool(
    host: dict, pool: dict, tokens: list, machines: list, release: str, now: datetime
) -> str:
    mcp = host.get("mcp") or {}
    resume = act("Resume", "POST /v1/admin/drain", "btn", body='{"resume": true}')
    banner = T["draining"].format(resume=resume) if host["draining"] else ""
    up = plural(pool["machines"]["running"], "running machine")
    drain = "" if host["draining"] else act(
        "Drain", "POST /v1/admin/drain", "btn danger hide-s", DRAIN,
        ask=f'Drain {host["hostname"]}? New starts are refused and {up} stop.',
    )  # fmt: skip
    if not banner and mcp.get("reach") == "public":
        banner = T["public"].format(url=escape(mcp["url"]))
    place = lambda m: (not m.get("asks"), ORDER.get(m["state"], 2), m["queued"] or 0,  # noqa: E731
                       m["name"])  # fmt: skip
    order = sorted(machines, key=place)
    rows = "".join(machine_row(m, now) for m in order)
    called = {m["id"]: m["name"] for m in machines}
    listed = "".join(token_row(t, called, machines, now) for t in tokens)
    empty = T["empty"].format
    body = T["pool"].format(
        banner=banner, cards=figures(host, pool, tokens, machines, now),
        needs=needs(host, pool, tokens, machines, now),
        machine_count=len(machines), token_count=sum(live(t, now) for t in tokens),
        host_acts=act(
            "Reap now", "POST /v1/admin/reap", "btn hide-s", REAP) + drain,
        machines=T["machines"].format(rows=rows) if machines else empty(
            said="No machines yet.", command="hostbox create --name first"),
        tokens=T["tokens"].format(rows=listed) if tokens else empty(
            said="No tokens yet.", command="hostbox token create NAME"),
    )  # fmt: skip
    fresh = '<span class="live" id="fresh"></span>'
    return shell(host["hostname"], body, about(host, release), counts(pool) + fresh)
