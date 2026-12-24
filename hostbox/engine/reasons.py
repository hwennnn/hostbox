"""Redact credentials and bound runtime and guest diagnostics."""

import json
import re

TOKENS = re.compile(r"(?:hb[ao]_|hostboxsec_)[A-Za-z0-9_-]+")


def hiding(values: list[str], seen=lambda v: v) -> list[str]:
    """A pattern for each stored value, as written, in JSON, and by repr; a short one
    only as a word of its own."""
    hidden = set()
    for value in filter(None, values):
        hidden.update((value, json.dumps(value)[1:-1], repr(value)[1:-1]))
    hidden = {seen(v) for v in hidden if v.strip()}
    return [re.escape(v) if len(v) >= 8 else rf"(?<!\w){re.escape(v)}(?!\w)"
            for v in sorted(hidden, key=len, reverse=True)]


def clean_reason(text: str, values: list[str]) -> str:
    def printable(value):
        return "".join(c if c.isprintable() else " " for c in value)

    patterns = hiding(values, printable)
    text = re.sub("|".join([TOKENS.pattern, *patterns]), "[redacted]", printable(text))
    return " ".join(text.split())[:300] or "runtime failure (no diagnostic text)"


GUEST = re.compile("|".join((
    TOKENS.pattern,
    r"[A-Za-z0-9_-]{22}\.[0-9a-f]{64}",  # a session's random part and its signature
    r"[A-Za-z0-9_-]{32,}",  # a ticket, a watch link's code, or a long path or hash
)))
EIGHT = re.compile(r"(?=([0-9A-Za-z](?:[- \n\r\t]*[0-9A-Za-z]){7}))")


def guest_said(data: bytes, values: list[str], is_code=lambda typed: False,
               most: int = 512, read: int = 8 * 2**10) -> str:  # fmt: skip
    """What a guest printed, for a log line: no stored value, nothing shaped like a
    credential, no `is_code` in any form, and bounded. Past `read` bytes, the run the
    cut ends may be a credential's start, so it goes too."""
    # ASCII alone: a code redeems after Unicode's upper(), which folds other letters.
    text = data[:read].decode("ascii", errors="replace")
    cut = len(text)
    while len(data) > read and cut and not text[cut - 1].isspace():
        cut -= 1  # the run the cut ends; a search for it from each start is quadratic
    text = text[:cut]
    codes = {m.group(1) for m in EIGHT.finditer(text) if is_code(m.group(1))}
    inside = [re.escape(v) for v in values if len(v) >= 4]  # in a header's format too
    codes = map(re.escape, sorted(codes, key=len, reverse=True))
    patterns = [*inside, *hiding(values), *codes]
    text = re.sub("|".join(patterns), "[redacted]", text) if patterns else text
    return repr(GUEST.sub("[redacted]", text)[:most])
