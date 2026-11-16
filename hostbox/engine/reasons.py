import json
import re

TOKENS = re.compile(r"(?:hb[ao]_|hostboxsec_)[A-Za-z0-9_-]+")


def clean_reason(text: str, values: list[str]) -> str:
    def printable(value):
        return "".join(c if c.isprintable() else " " for c in value)

    hidden = set()
    for value in filter(None, values):
        hidden.update((value, json.dumps(value)[1:-1], repr(value)[1:-1]))
    hidden = {printable(v) for v in hidden if v.strip()}
    patterns = [re.escape(v) if len(v) >= 8 else rf"(?<!\w){re.escape(v)}(?!\w)"
                for v in sorted(hidden, key=len, reverse=True)]
    text = re.sub("|".join([TOKENS.pattern, *patterns]), "[redacted]", printable(text))
    return " ".join(text.split())[:300] or "runtime failure (no diagnostic text)"
