"""Stands in for macOS security and for secret-tool, so no test reaches a real
keychain. Items live in one JSON file, and every call is logged."""

import json
import os
import shlex
import sys
import time
from pathlib import Path

store = Path(os.environ["FAKE_KEYCHAIN"])
items = json.loads(store.read_text()) if store.exists() else {}
argv = sys.argv[2:]
if (tool := sys.argv[1]) == "security" and argv == ["-i"]:
    argv = shlex.split(sys.stdin.readline())
with open(f"{store}.log", "a") as log:
    print(json.dumps([tool, *argv[:1]]), file=log)
verb = argv[0]
if tool == "security" and os.environ.get("FAKE_KEYCHAIN_NONE"):
    # As security does where HOME has no default keychain: it says so at
    # once, and a write waits out a timeout and fails.
    if verb != "default-keychain":
        time.sleep(10)
    sys.exit("security: A default keychain could not be found.")
if verb == "default-keychain":
    sys.exit(print(f"    \"{store}\""))


def after(word):
    return argv[argv.index(word) + 1]


key = after("-a" if tool == "security" else "account")
if verb in ("add-generic-password", "store"):
    items[key] = after("-w") if tool == "security" else sys.stdin.read()
elif verb in ("find-generic-password", "lookup"):
    if key not in items:
        sys.exit(44)
    print(items[key])
elif verb in ("delete-generic-password", "clear"):
    items.pop(key, None)
store.write_text(json.dumps(items))
