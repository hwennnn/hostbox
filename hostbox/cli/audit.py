from datetime import UTC, datetime, timedelta

from hostbox.cli import commands
from hostbox.client.client import Client

NONE = "No entries: a token's reads that succeeded are not in the trail."


def ago(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    at = datetime.now(UTC) - timedelta(seconds=seconds)
    return at.isoformat(timespec="seconds").replace("+00:00", "Z")


def show(client: Client, args) -> None:
    entries = client.audit(args.token, ago(args.since), ago(args.until))
    rows = [("TIME", "TOKEN", "CALL", "MACHINE", "STATUS", "COMMAND")] + [
        (
            e["at"], e["tokenName"], e["call"], e["machineId"] or "-",
            " ".join(filter(None, (str(e["status"]), e["code"]))), e["command"] or "",
        )
        for e in entries
    ]  # fmt: skip
    text = commands.table(rows) if entries else NONE
    commands.show(args, {"entries": entries}, text)
