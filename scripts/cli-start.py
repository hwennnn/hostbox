"""Usage: uv run python scripts/cli-start.py [--runs N] [--cold] [TREE ...]

Time how long a hostbox command takes to start, on a hostboxd of its own on the
`fake` runtime with one running machine. It prints the load, the interpreter's
floor, the median and p95 of `--version`, `ls`, and `exec m -- true` for each
TREE (a checkout, this one by default; give two to compare them, run in turn in
the same minutes), where one `exec` of the last tree goes, and the ten imports
of that `exec` that take longest. `--cold` times each command with no compiled
bytecode, hostbox's or the standard library's, as an install that compiled
none would. Its numbers are relative: say the machine and its load with them.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from statistics import median
from threading import Thread

from hostbox.dirs import NAMES

HERE = Path(__file__).resolve().parents[1]
RUN = "import sys; from hostbox.cli.main import main; sys.exit(main())"
COMMANDS = (("--version",), ("ls",), ("exec", "m", "--", "true"))
# One exec, with a mark at each step: the parent's clock is the same wall clock.
SPLIT = """
import json, sys, time
marks = {"started": time.time_ns()}
def mark(name):
    marks.setdefault(name, time.time_ns())
sys.modules.setdefault("httpx._main", None)  # as main does before it imports httpx
import hostbox.cli.acting, hostbox.cli.guest, hostbox.cli.main as main
import hostbox.client.hosts as hosts
from hostbox.client.client import Client
mark("imported")
build = main.build
def parsed(*argv):
    parser = build(*argv)
    inner = parser.parse_args
    parser.parse_args = lambda *a: (inner(*a), mark("parsed"))[0]
    return parser
main.build = parsed
reach = hosts.reach
class Held:
    def __init__(self, *a):
        self.held = reach(*a)
    def __enter__(self):
        client = self.held.__enter__()
        mark("reached")
        return client
    def __exit__(self, *a):
        return self.held.__exit__(*a)
hosts.reach = Held
exec_ = Client.exec
Client.exec = lambda self, *a: (mark("asked"), exec_(self, *a), mark("ran"))[1]
code = main.main(sys.argv[1:])
mark("returned")
sys.stderr.write("MARKS " + json.dumps(marks) + "\\n")
sys.exit(code)
"""
STEPS = (
    ("interpreter start", "spawned", "started"),
    ("imports", "started", "imported"),
    ("argument parsing", "imported", "parsed"),
    ("host read and client", "parsed", "asked"),
    ("the exec request", "asked", "ran"),
    ("output and return", "ran", "returned"),
    ("exit", "returned", "ended"),
)


def isolated(home: str) -> dict:
    """The environment of all it starts: every hostbox folder in HOME, a free port,
    and no other HOSTBOX_ variable, so no state or host but its own is touched."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
    return kept | dict.fromkeys(NAMES, home) | {"HOME": home, "HOSTBOX_PORT": "0"}


def daemon(home: str) -> tuple[subprocess.Popen, str]:
    up = [sys.executable, "-c", RUN, "up", "--runtime", "fake"]
    served = subprocess.Popen(up, env=isolated(home), stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True)  # fmt: skip
    for line in served.stderr:
        if found := re.search(r"running on (http://127\.0\.0\.1:\d+)", line):
            Thread(target=served.stderr.read, daemon=True).start()
            if Path(home, "hostbox.sqlite3").is_file():
                return served, found.group(1)
            served.terminate()
            raise SystemExit(f"hostboxd keeps its data outside {home}: stopped")
    raise SystemExit("hostboxd exited before it listened")


def timed(argv: list[str], env: dict) -> float:
    began = time.perf_counter()
    ran = subprocess.run(argv, env=env, capture_output=True)
    if ran.returncode:
        raise SystemExit(f"{argv} failed: {ran.stderr.decode()}")
    return (time.perf_counter() - began) * 1000


def row(name: str, samples: list[float]) -> str:
    ranked = sorted(samples)
    p95 = ranked[max(0, round(len(ranked) * 0.95) - 1)]
    return f"{median(ranked):8.1f} {p95:8.1f}  {name}"


def main() -> None:
    words = sys.argv[1:]
    runs = int(words[words.index("--runs") + 1]) if "--runs" in words else 20
    cold = "--cold" in words
    skip = {i + 1 for i, word in enumerate(words) if word == "--runs"}
    trees = [Path(w).resolve() for i, w in enumerate(words)
             if not w.startswith("--") and i not in skip] or [HERE]  # fmt: skip
    with tempfile.TemporaryDirectory() as home:
        os.chdir(home)  # Python puts the folder it runs in first on its path.
        served, url = daemon(home)
        try:
            env = isolated(home) | {"HOSTBOX_URL": url}
            measure(trees, runs, cold, env | {"PYTHONPATH": str(trees[-1])})
        finally:
            served.terminate()
            served.wait(10)


def measure(trees: list[Path], runs: int, cold: bool, env: dict) -> None:
    python = [sys.executable]
    subprocess.run([*python, "-c", RUN, "create", "--name", "m"], env=env, check=True,
                   capture_output=True)  # fmt: skip
    cases = {"python -S -c pass": ([*python, "-S", "-c", "pass"], env),
             "python -c pass": ([*python, "-c", "pass"], env)}  # fmt: skip
    for tree in trees:
        for command in COMMANDS:
            name = f"{tree.name}: hostbox {' '.join(command)}"
            argv = [*python, "-c", RUN, *command]
            cases[name] = (argv, env | {"PYTHONPATH": str(tree)})
    samples: dict[str, list[float]] = {name: [] for name in cases}
    for _ in range(runs):
        for name, (argv, given) in cases.items():
            if cold:
                fresh = tempfile.mkdtemp(dir=env["HOME"])
                given = given | {"PYTHONPYCACHEPREFIX": fresh}
            samples[name].append(timed(argv, given))
    load = ", ".join(f"{n:.2f}" for n in os.getloadavg())
    print(f"{sys.platform}, load {load}, {runs} runs{', cold' if cold else ''}")
    print(f"{'median':>8} {'p95':>8}  ms")
    for name, got in samples.items():
        print(row(name, got))
    split(python, env, runs)
    imports(python, env)


def split(python: list[str], env: dict, runs: int) -> None:
    steps: dict[str, list[float]] = {name: [] for name, _, _ in STEPS}
    for _ in range(runs):
        marks = {"spawned": time.time_ns()}
        ran = subprocess.run([*python, "-c", SPLIT, *COMMANDS[2]], env=env,
                             capture_output=True, text=True)  # fmt: skip
        marks["ended"] = time.time_ns()
        if ran.returncode:
            raise SystemExit(f"the split exec failed: {ran.stderr}")
        said = next(x for x in ran.stderr.splitlines() if x.startswith("MARKS "))
        marks |= json.loads(said.removeprefix("MARKS "))
        for name, start, end in STEPS:
            steps[name].append((marks[end] - marks[start]) / 1e6)
    print("\nexec, step by step")
    for name, got in steps.items():
        print(row(name, got))


def imports(python: list[str], env: dict) -> None:
    ran = subprocess.run([*python, "-X", "importtime", "-c", RUN, *COMMANDS[2]],
                         env=env, capture_output=True, text=True)  # fmt: skip
    found = re.findall(r"import time:\s+\d+ \|\s+(\d+) \|( *)(\S+)", ran.stderr)
    depth = min(len(spaces) for _, spaces, _ in found)
    top = sorted(((int(us), name) for us, spaces, name in found
                  if len(spaces) == depth), reverse=True)  # fmt: skip
    print(f"\nexec's imports, {sum(us for us, _ in top) / 1000:.1f} ms in all")
    for us, name in top[:10]:
        print(f"{us / 1000:8.1f}  {name}")


if __name__ == "__main__":
    main()
