"""Identify and purge Docker volumes owned by an installation."""

import asyncio
import json
from urllib.parse import quote

from hostbox.host.box import SOCKET, Box, Failed
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.docker_socket import Engine


def ask(box: Box, method: str, path: str):
    return asyncio.run(Engine(str(box.at(SOCKET))).request(method, path))


def listed(box: Box, label: str) -> tuple[list[str], list[str]] | None:
    """The volumes labelled `label`, and the engine's `Warnings`, one for each
    driver that could not list, or None when the API does not answer."""
    path = f"/volumes?filters={quote(json.dumps({'label': [label]}))}"
    try:
        status, said = ask(box, "GET", path)
    except RuntimeUnavailable:
        return None
    if status != 200 or not isinstance(said, dict):
        return None
    names = [volume["Name"] for volume in said.get("Volumes") or []]
    return names, [str(warning) for warning in said.get("Warnings") or []]


def purge(box: Box, label: str) -> list[str]:
    """Removes this install's volumes from hostboxd's engine, never the CLI's own
    pick, and answers what a purge says last of how it listed them."""
    shown = f"docker volume ls --filter {label}"
    found = listed(box, label.removeprefix("label="))
    if found is None:
        cli = ("docker", "volume")  # box.run reaches hostboxd's engine
        try:
            names = box.run((*cli, "ls", "-q", "--filter", label)).split()
        except Failed:  # no engine there, so no volume of this install to remove
            return [
                f"No engine answers at {SOCKET}, where hostboxd's is, so no volume "
                f"was looked for; if one runs there later, this shows any left: {shown}"
            ]
        if names:
            box.run((*cli, "rm", *names))
        return [
            "The engine's API did not answer, so docker volume ls listed the volumes, "
            "and it may have left out one of this install on a driver that could not "
            f"list; once every volume driver answers, this shows any left: {shown}"
        ]
    names, warnings = found
    for name in names:  # through the API that listed it, so on the same engine
        try:
            status, said = ask(box, "DELETE", f"/volumes/{quote(name)}")
        except RuntimeUnavailable as why:
            raise Failed(f"removing volume {name}: {why}") from why
        if status == 409:
            raise Failed(f"volume {name} is in use: {(said or {}).get('message')}")
    return [
        f"The engine listed volumes in part ({'; '.join(warnings)}), so a volume of "
        "this install may be left. Once that driver answers, this shows any left:",
        shown,
    ] if warnings else []
