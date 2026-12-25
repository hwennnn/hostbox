import re
from typing import TextIO

REPLACEMENT = "�"
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
CONTROL_BUT_LINES = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def inert(text: str) -> str:
    """For a name, a row, or an error, which stays on its one line."""
    return CONTROL.sub(REPLACEMENT, text)


def legible(text: str) -> str:
    """For text of many lines. A carriage return goes: it writes over a line."""
    return CONTROL_BUT_LINES.sub(REPLACEMENT, text)


def write(args, place: TextIO, text: str) -> None:
    """Guest output: a terminal gets it legible, and anything else byte for byte."""
    place.write(text if args.raw or not place.isatty() else legible(text))
    place.flush()
