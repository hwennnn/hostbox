"""How old the Debian packages are in the installed release's base."""

import json
from datetime import UTC, date, datetime

from hostbox.host.box import Box
from hostbox.host.checks import Finding, Verdict
from hostbox.host.own import OPT, installed_version

# scripts/snapshot-pin.sh's max_days: a release refuses a pin older than this.
MAX_DAYS = 14
UPGRADE = (
    "install a newer release with its install.sh, or sudo hostbox host upgrade "
    "--from RELEASE, then make machines again, since each keeps its template"
)


KEEPS = (
    "a machine keeps the template it was made from, and a template built or "
    "imported here is not judged"
)


def today() -> date:
    return datetime.now(UTC).date()


def snapshot(box: Box) -> str | None:
    """The day of the Debian snapshot the installed release's base came from."""
    version = installed_version(box)
    manifest = box.at(OPT) / str(version) / "release/manifest.json"
    try:
        day = json.loads(manifest.read_text())["debianSnapshot"]
        return date.fromisoformat(day).isoformat()
    except (OSError, ValueError, KeyError, TypeError):
        return None


def finding(box: Box) -> Finding | None:
    if installed_version(box) is None:
        return None
    day = snapshot(box)
    if day is None:
        unknown = "this release records no Debian snapshot, so its age is unknown"
        said = f"{unknown}: {UPGRADE}"
        return Finding("Debian packages", Verdict.WARN, said)
    days = (today() - date.fromisoformat(day)).days
    if days < 0:
        said = f"this release's Debian snapshot, {day}, is after today, so its age"
        return Finding("Debian packages", Verdict.WARN, f"{said} is unknown: {UPGRADE}")
    said = f"from {day}, {days} days ago"
    if days <= MAX_DAYS:
        said += f", for machines made from this release's base; {KEEPS}"
        return Finding("Debian packages", Verdict.OK, said)
    said += (
        f", past {MAX_DAYS}, so machines made from base lack every Debian security "
        f"fix since: {UPGRADE}"
    )
    return Finding("Debian packages", Verdict.WARN, said)
