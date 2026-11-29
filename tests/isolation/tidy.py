import subprocess
from time import monotonic, sleep


def docker(*argv, run=subprocess.run):
    """A removal may be refused, and an image may be gone. Anything else that
    fails is an engine that did not answer, which is not an empty list."""
    done = run(["docker", *argv], capture_output=True, text=True)
    asked = argv[0] not in ("rm", "rmi") and "No such image" not in done.stderr
    if done.returncode and asked:
        raise RuntimeError(f"docker {argv[0]} failed: {done.stderr.strip()}")
    return done.stdout


def forget_template(name, tag, run=docker, seconds=60, tick=0.5):
    """An installed hostboxd holds every tagged template, and puts a holder back
    while the tag stays, so the tag goes first. Then the holders and the image."""
    found = run("image", "inspect", "--format", "{{.Id}}", tag).strip()
    run("rmi", "-f", tag)
    holders = f"label=hostbox.hold={name}"
    ends = monotonic() + seconds
    while True:
        if held := run("ps", "-aq", "--filter", holders).split():
            run("rm", "-f", *held)
        if found and run("image", "inspect", "--format", "{{.Id}}", found).strip():
            run("rmi", found)
        left = run("ps", "-aq", "--filter", holders).split()
        if found and run("image", "inspect", "--format", "{{.Id}}", found).strip():
            left.append(found)
        if not left:
            return
        if monotonic() > ends:
            raise AssertionError(f"the engine kept what the suite made: {left}")
        sleep(tick)


def forget_volumes(names, run=docker):
    """Only the volumes the suite saw its own machine mount, by id, and no other."""
    for name in names:
        if run("volume", "ls", "-q", "--filter", f"name=^{name}$").split():
            run("volume", "rm", name)
