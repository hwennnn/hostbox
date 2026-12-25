from pathlib import Path
from urllib.parse import quote

from hostbox.cli.commands import show
from hostbox.cli.connect import open_page
from hostbox.client.client import Client


def said(desktop: dict) -> str:
    if not desktop["running"]:
        return "the desktop is not running"
    size = f"{desktop['width']}x{desktop['height']}"
    if desktop["controller"] == "human" and not desktop["yours"]:
        return (f"the desktop runs at {size}; a person holds the controls from another "
                "session: hand back in its viewer, or close it and the agent has them "
                "30 seconds later")  # fmt: skip
    return f"the desktop runs at {size}; {desktop['controller']} holds the controls"


def action(name: str):
    def run(client: Client, args) -> None:
        answer = client.desktop(args.machine, {"action": name})
        show(args, answer, f"{args.machine}: {said(answer)}")

    return run


def screenshot(client: Client, args) -> None:
    png = client.screenshot(args.machine)
    path = Path(args.output or f"{args.machine}.png")
    path.write_bytes(png)
    show(args, {"path": str(path), "bytes": len(png)}, f"wrote {path}")


def open_screen(client: Client, args) -> None:
    """Signed in as hostbox open signs in. The page asks for its own tickets,
    so none is ever in the address."""
    name = client.machine(args.machine)["name"]
    taking = "?control" if getattr(args, "control", False) else ""
    open_page(client, args, f"/m/{quote(name, safe='')}/screen{taking}")
