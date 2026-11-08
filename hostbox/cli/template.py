import os
import subprocess
import sys
from pathlib import Path

from hostbox.cli.host import STOPPED, as_root, target
from hostbox.host.install import add_named_template


def image(folder: str, tag: str, label: str) -> str:
    context = Path(__file__).parents[2] / "templates" / folder
    argv = ["docker", "build", "-q", "-t", tag, "--label", label, str(context)]
    built = subprocess.run(argv, check=True, capture_output=True, text=True)
    return built.stdout.strip()


def build(template_id: str, folder: str | None = None) -> str:
    tag, label = f"hostbox-template-{template_id}", f"hostbox.template={template_id}"
    digest = image(folder or template_id, tag, label)
    pinned = ["docker", "tag", digest, f"{tag}:{digest.removeprefix('sha256:')[:12]}"]
    subprocess.run(pinned, check=True, capture_output=True)
    return digest


def tools() -> str:
    return image("export", "hostbox-export-tools", "hostbox.tools=export")


def export(template_id: str, agent: Path, output: Path) -> None:
    label = f"hostbox.template={template_id}"
    helper = tools()
    argv = ["docker", "create", "--pull", "never", "--label", label]
    argv += [f"hostbox-template-{template_id}"]
    created = subprocess.run(argv, check=True, capture_output=True, text=True)
    container = created.stdout.strip()
    output = output.resolve()
    argv = ["docker", "run", "--rm", "-i", "--network", "none", "--label", label]
    argv += ["-v", f"{agent.resolve()}:/in/agent:ro", "-v", f"{output.parent}:/out"]
    argv += [helper, output.name, f"{os.getuid()}:{os.getgid()}"]
    try:
        reader = ["docker", "export", container]
        with subprocess.Popen(reader, stdout=subprocess.PIPE) as tree:
            subprocess.run(argv, stdin=tree.stdout, check=True)
        if tree.returncode:
            raise subprocess.CalledProcessError(tree.returncode, tree.args)
    finally:
        subprocess.run(["docker", "rm", container], check=True, capture_output=True)


def fetch(template_id: str) -> int:
    try:
        as_root()
        add_named_template(target(), template_id)
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    print(f"Template {template_id} is on this host.")
    return 0


def run(_client, args) -> int | None:
    if args.action == "export":
        export(args.template, args.agent, args.output)
    elif args.action == "install":
        return fetch(args.template)
    else:
        print(build(args.template))
