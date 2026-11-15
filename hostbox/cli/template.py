import hashlib
import io
import os
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path

from hostbox.cli.host import STOPPED, as_root, target
from hostbox.host.install import add_named_template
from hostbox.host.own import installed_here
from hostbox.host.plan import Refused
from hostbox.host.release import hold_argv, holder_name

USERS = {"agent": "1000", "init": "1001", "desktop": "1002"}
PASSWD, PROCESS_1 = "/etc/hostbox/passwd", "/usr/local/bin/hostbox-init"
JOB = "/usr/local/bin/hostbox-job"
SHIPPED = {
    PROCESS_1: "1c97218cd4dc2d4c16d9cd2b2cd18a27cf4a828b59761efee0f1962417eff983",
    JOB: "94596db732053407f5e0f72a3265096a9c811f96d5c239a1a7fab26d6576f2e4",
}
ROLE = {PROCESS_1: "process 1", JOB: "the jobs helper"}


def docker(*argv: str, text: bool = True) -> subprocess.CompletedProcess:
    env = os.environ | {"BUILDX_NO_DEFAULT_ATTESTATIONS": "1"}
    return subprocess.run(
        ["docker", *argv], check=True, capture_output=True, text=text, env=env
    )


def image(folder: str, tag: str, label: str, dockerfile: Path | None = None) -> str:
    file = dockerfile or Path(__file__).parents[2] / "templates" / folder / "Dockerfile"
    argv = ["build", "-q", "-t", tag, "--label", label, "-f", str(file)]
    docker(*argv, str(file.parent))
    # Not what the build prints: with no attestation, buildx on the containerd image
    # store prints the digest of the image's config, which is not its id.
    return docker("image", "inspect", "--format", "{{.Id}}", tag).stdout.strip()


def copied(container: str, path: str) -> tuple[int, bytes] | None:
    try:
        tree = docker("cp", "-L", f"{container}:{path}", "-", text=False).stdout
    except subprocess.CalledProcessError:
        return None
    with tarfile.open(fileobj=io.BytesIO(tree)) as archive:
        member = archive.next()
        if member is None or not member.isfile():
            return None
        return member.mode, archive.extractfile(member).read()


def account(fields: list[str]) -> bool:
    """A whole passwd row: seven fields, numeric ids, and an absolute home and
    shell, so the user can log in as process 1 expects."""
    return (
        len(fields) == 7 and fields[2].isdigit() and fields[3].isdigit()
        and fields[5].startswith("/") and fields[6].startswith("/")
    )  # fmt: skip


def missing(digest: str, label: str) -> list[str]:
    argv = ["create", "--pull", "never", "--network", "none", "--label", label]
    container = docker(*argv, "--entrypoint", PROCESS_1, digest).stdout.strip()
    try:
        passwd = copied(container, PASSWD)
        files = {path: copied(container, path) for path in SHIPPED}
    finally:
        docker("rm", "--volumes", container)
    rows = (passwd or (0, b""))[1].decode(errors="replace").splitlines()
    found = {(f[0], f[2]) for row in rows if account(f := row.split(":"))}
    lacking = [f"{n} (uid {u})" for n, u in USERS.items() if (n, u) not in found]
    said = [f"{PASSWD} lacks the users {', '.join(lacking)}"] if lacking else []
    for path, want in SHIPPED.items():
        file, what = files[path], f"{path}, {ROLE[path]},"
        if file is None or file[0] & 0o005 != 0o005:
            said.append(f"{what} is not a file every user can run")
        elif (got := hashlib.sha256(file[1]).hexdigest()) != want:
            said.append(f"{what} is not hostbox's own: sha256 {got}, not {want}")
    return said


def build(
    template_id: str, folder: str | None = None, dockerfile: Path | None = None
) -> str:
    tag, label = f"hostbox-template-{template_id}", f"hostbox.template={template_id}"
    candidate = f"hostbox-candidate-{template_id}:{uuid.uuid4().hex}"
    digest = image(folder or template_id, candidate, label, dockerfile)
    try:
        if lacking := missing(digest, label):
            raise Refused(f"{'; and '.join(lacking)}, so this is not a template")
        version = digest.removeprefix("sha256:")[:12]
        docker("tag", digest, f"{tag}:latest")
        docker("tag", digest, f"{tag}:{version}")
        if installed_here(target()):  # whose upgrade or purge can remove a holder
            try:
                docker("container", "inspect", holder_name(template_id, version))
            except subprocess.CalledProcessError:
                docker(*hold_argv(template_id, version))
    finally:
        docker("rmi", candidate)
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
        return built(args.template, args.dockerfile)


def built(template_id: str, dockerfile: Path | None) -> int:
    try:
        print(build(template_id, dockerfile=dockerfile and dockerfile.resolve()))
    except subprocess.CalledProcessError as why:
        print(f"hostbox: docker {why.cmd[1]} failed: {why.stderr}", file=sys.stderr)
        return 1
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    return 0
