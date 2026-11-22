"""Which credential a command sends to a host saved with --owner, by the one
rule in docs/spec/security.md: a command that makes something goes as this
computer's agent, and as the owner only when the host's answer shows the agent
token cannot; every other command goes as the owner."""

import sys
from datetime import UTC, datetime, timedelta

from hostbox.client import keychain
from hostbox.client.client import Client, HostboxError, made_here
from hostbox.client.hosts import load

INSTEAD = "so this uses the agent token saved here, which sees only its own machines"
MADE = (
    "This was made as the owner, so this computer's agent, whose token lists "
    "only its own, will not see it"
)
WIDER = (
    "; a token of scope all may: make one with hostbox token create NAME --all, "
    "then run this again with HOSTBOX_TOKEN set to it"
)
# A scope, a source it does not see, or its own limit: what the owner may pass.
CANNOT = {"permission_denied", "not_found", "quota_exceeded"}
# A Mac renews its owner credential this near its end, in 60 of its 90 days.
RENEW_DAYS = 30


def credential(
    host: str, saved: dict, client: Client, renews: bool = True
) -> tuple[str, str] | None:
    """A host saved with --owner keeps a credential of scope owner in this
    computer's keychain, sent in place of the agent token, and only to the
    address it was made through. None once the client holds it, or why not and
    what then."""
    place = saved["owner"]
    again = f"{pairs(host, saved['address'], saved.get('lima'))} pairs one"
    if not (kept := keychain.read(place)):
        return f"{host}'s owner credential {place} is missing here", again
    if why := keychain.elsewhere(kept, saved, own=True):
        said = f"{host}'s owner credential {place} {why}, so it is not sent there"
        said += f"; hostbox hosts rm {host} forgets this host and leaves it alone"
        raise HostboxError(made_here("bad_request", said, False), 400)
    if saved.get("lima") and not client.tunneled:
        # The item was unreadable when the command chose where to go, so it is on
        # the loopback port, which does not prove the virtual machine.
        why = f"{host}'s owner credential {place} could not be read at first, so it"
        return f"{why} is not sent to {client.url}", "run the command again"
    # The token and secrets verbs never renew: a revoke of this very credential
    # must end it, not find a new one made first.
    before, handle = client.token, place.partition(":")[2]
    mac = saved.get("lima") if renews else None
    # A Mac's probe also says when the credential ends, so it costs no request.
    probe = ("/v1/admin/tokens", {"madeBy": handle}) if mac else ("/v1/host", None)
    client.use(kept.token)
    try:
        found = client.request("GET", probe[0], params=probe[1], budget=0)
        client.sent = "owner"
    except HostboxError as error:
        client.use(before)
        if error.code == "quota_exceeded":
            wait = error.error["retryAfterSeconds"] or 60
            why = f"{host} is refusing tokens for {wait}s, so it cannot tell whether"
            return f"{why} its owner credential is live", "then it is tried"
        if error.code != "invalid_key":
            raise
        why = f"{host}'s owner credential was refused: it was revoked or has expired"
        if not mac:
            return why, again
        failed = renewed(host, saved, client, why)
        return (f"{why}, and {failed}", again) if failed else None
    if mac and ends_soon(found):
        soon = f"{host}'s owner credential {handle} ends within {RENEW_DAYS} days"
        if failed := renewed(host, saved, client, soon):
            print(f"{soon}, and {failed}", file=sys.stderr)
    return None


def renewed(host: str, saved: dict, client: Client, why: str) -> str | None:
    """A Mac's account reaches root in its virtual machine with no prompt, so a
    credential near its end, or past it, is made again there: None once the
    client holds the new one, or why it could not be."""
    from hostbox.cli import connect  # It imports this module.

    try:
        client.use(connect.renew(host, saved))
    except HostboxError as error:
        return f"no new one was made: {error.message}"
    client.sent = "owner"
    print(f"{why}, so a new one was made through limactl shell", file=sys.stderr)
    return None


def ends_soon(found: dict) -> bool:
    """Whether the credential an answer to ?madeBy= names as its maker ends
    within RENEW_DAYS."""
    ends = (found.get("maker") or {}).get("expiresAt")
    left = ends and datetime.fromisoformat(ends) - datetime.now(UTC)
    return bool(left) and left < timedelta(days=RENEW_DAYS)


def owned(host: str | None, client: Client) -> dict:
    """The host's file, when it keeps an owner credential this command may send:
    not to hostbox mcp, nor in place of an agent token in HOSTBOX_TOKEN."""
    saved = load(host) if host and client.sent == "saved" else {}
    return saved if saved.get("owner") else {}


def choose(client: Client, args) -> None:
    host, maker = args.chosen, getattr(args, "maker", False)
    saved = {} if getattr(args, "agent", False) else owned(host, client)
    if maker:
        client.on_refusal = lambda error: again(client, args, saved, error)
    elif saved and getattr(args, "credential", "") != "quiet":
        if why := credential(host, saved, client):
            print(f"{why[0]}, {INSTEAD}; {why[1]}", file=sys.stderr)


def again(client: Client, args, saved: dict, error: HostboxError) -> bool:
    """Once per command: the agent token was refused, so the owner credential
    goes, or the refusal says why it cannot, so nothing is ever made by an
    identity the keychain chose."""
    if error.code not in CANNOT or error.retryable:
        return False
    client.on_refusal = None
    if saved and not (why := credential(args.chosen, saved, client)):
        args.as_owner = True
        return True
    if saved and error.code == "not_found":  # True of a name that is nowhere too.
        more = f"; {why[0]}, so only what this computer's agent made was searched"
        more += f"; {why[1]}"
    elif saved:
        more = f"; {why[0]}; {why[1]}"
    elif error.code != "permission_denied":
        return False
    elif way := as_owner(client, args.chosen):
        more = f"; {way} makes it from this computer{sudo(client)}"
    else:
        more = WIDER + (f" and HOSTBOX_HOST={args.chosen}" if args.chosen else "")
    # The same words whatever was named, so they tell an own token nothing.
    error.message = error.error["message"] = error.message + more
    return False


def made(args, code: int) -> None:
    """Said only of a command that ended well: one refused as the owner too, or
    whose machine did not come to be, made nothing."""
    if code == 0 and getattr(args, "as_owner", False):
        print(MADE, file=sys.stderr)


def as_owner(client: Client, host: str | None) -> str | None:
    """How the owner acts from this computer, for a host saved by ssh:// or a
    Mac's own virtual machine."""
    address = client.address or ""
    if (address.startswith("ssh://") or client.lima) and client.sent != "env":
        return pairs(host, address, client.lima)
    return None


def pairs(host: str | None, address: str, lima: str | None) -> str:
    if lima:
        return f"hostbox connect local --name {host}"
    return f"hostbox connect {address} --name {host} --owner"


def sudo(client: Client) -> str:
    """Root in a Mac's virtual machine asks for nothing."""
    return "" if client.lima else ", after one sudo"
