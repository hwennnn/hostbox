"""Which credential a command sends to a host saved with --owner, by the one
rule in docs/spec/security.md: a command that makes something goes as this
computer's agent, and as the owner only when the host's answer shows the agent
token cannot; every other command goes as the owner."""

import sys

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


def credential(host: str, saved: dict, client: Client) -> tuple[str, str] | None:
    """A host saved with --owner keeps a credential of scope owner in this
    computer's keychain, sent in place of the agent token, and only to the
    address it was made through. None once the client holds it, or why not and
    what then."""
    place = saved["owner"]
    again = f"hostbox connect {saved['address']} --name {host} --owner pairs one"
    if not (kept := keychain.read(place)):
        return f"{host}'s owner credential {place} is missing here", again
    if why := keychain.elsewhere(kept, saved, own=True):
        said = f"{host}'s owner credential {place} {why}, so it is not sent there"
        said += f"; hostbox hosts rm {host} forgets this host and leaves it alone"
        raise HostboxError(made_here("bad_request", said, False), 400)
    before = client.token
    client.use(kept.token)
    try:
        client.request("GET", "/v1/host", budget=0)
        client.sent = "owner"
        return None
    except HostboxError as error:
        client.use(before)
        if error.code == "quota_exceeded":
            wait = error.error["retryAfterSeconds"] or 60
            why = f"{host} is refusing tokens for {wait}s, so it cannot tell whether"
            return f"{why} its owner credential is live", "then it is tried"
        if error.code != "invalid_key":
            raise
    why = f"{host}'s owner credential was refused: it was revoked or has expired"
    return why, again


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
    if saved:
        more = f"; {why[0]}; {why[1]}"
    elif error.code != "permission_denied":
        return False
    elif way := as_owner(client, args.chosen):
        more = f"; {way} makes it from this computer, after one sudo"
    else:
        more = WIDER + (f" and HOSTBOX_HOST={args.chosen}" if args.chosen else "")
    # The same words whatever was named, so they tell an own token nothing.
    error.message = error.error["message"] = error.message + more
    return False


def made(args) -> None:
    if getattr(args, "as_owner", False):
        print(MADE, file=sys.stderr)


def as_owner(client: Client, host: str | None) -> str | None:
    """How the owner acts from this computer, for a host saved by ssh://."""
    address = client.address or ""
    if address.startswith("ssh://") and client.sent != "env":
        return f"hostbox connect {address} --name {host} --owner"
    return None
