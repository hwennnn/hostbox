import ctypes
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from hostbox.cli.commands import counted, freed, show, staying
from hostbox.cli.host import STOPPED, as_root, owner, target
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import dirs
from hostbox.host import builds
from hostbox.host.box import Box
from hostbox.host.install import add_named_template, saved_config
from hostbox.host.own import DATA
from hostbox.host.plan import Refused
from hostbox.host.release import add_rootfs
from hostbox.runtime.docker import OWN_MOUNTS, clean, unfit

USERS = {"agent": "1000", "init": "1001", "desktop": "1002"}
PASSWD, PROCESS_1 = "/etc/hostbox/passwd", "/usr/local/bin/hostbox-init"
JOB = "/usr/local/bin/hostbox-job"
SHIPPED = {
    PROCESS_1: "1c97218cd4dc2d4c16d9cd2b2cd18a27cf4a828b59761efee0f1962417eff983",
    JOB: "94596db732053407f5e0f72a3265096a9c811f96d5c239a1a7fab26d6576f2e4",
}
NO_DOCKER = (
    "template build needs Docker, which this host lacks: install Docker's engine, or "
    "on a Docker host, from a checkout of hostbox with the guest agent built, run "
    "hostbox template build {0} and hostbox template export {0} for this host's "
    "/var/lib/hostbox/templates as {0}-<sha256>.ext4"
)
NO_TOOLS = (
    "this release carries no export tools and guest agent, which a release built with "
    "HOSTBOX_KERNEL and HOSTBOX_AGENT does; install one, or make the root filesystem "
    "on a Docker host from a checkout with hostbox template export"
)
ROLE = {PROCESS_1: "process 1", JOB: "the jobs helper"}
TEMPLATES = Path(__file__).parents[2] / "templates"
# On an install, the release this hostbox came in, which carries the templates' sources.
RELEASE = Path(sys.prefix) / "release"


def docker(*argv: str, text: bool = True, step=None) -> subprocess.CompletedProcess:
    """With `step`, each image id the legacy builder prints goes there as it prints it,
    once the step's image is made; BuildKit makes no image for a step."""
    env = os.environ | {"BUILDX_NO_DEFAULT_ATTESTATIONS": "1"}
    if step is None:
        return subprocess.run(
            ["docker", *argv], check=True, capture_output=True, text=text, env=env
        )
    with TemporaryFile() as said:
        pipe = subprocess.PIPE
        with subprocess.Popen(["docker", *argv], stdout=pipe, stderr=said, env=env,
                              text=True, preexec_fn=dies_with_us) as child:  # fmt: skip
            for line in child.stdout:
                if found := STEP.fullmatch(line.rstrip()):
                    step(found[1])
        said.seek(0)
        err = said.read().decode(errors="replace")
    if child.returncode:
        raise subprocess.CalledProcessError(child.returncode, child.args, "", err)
    return subprocess.CompletedProcess(child.args, 0, "", err)


STEP = re.compile(r" ---> ([0-9a-f]{12})")


def dies_with_us() -> None:
    """A client killed with us has the engine end the build; one left running would
    make the step's image after no one is there to record it."""
    with suppress(AttributeError, OSError):
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)  # Linux only


def image(
    folder: str,
    tag: str,
    label: str,
    dockerfile: Path | None = None,
    context: Path | None = None,
) -> str:
    file = dockerfile or TEMPLATES / folder / "Dockerfile"
    # BuildKit runs no container of the engine's, and takes --force-rm as a no-op.
    argv = ["build", "--force-rm", "-t", tag, "--label", label, "-f", str(file)]
    listed = docker("images", "-a", "-q", "--no-trunc").stdout.split()
    data, install = dirs().data, (RELEASE / "manifest.json").is_file()
    theirs = builds.before(data, label, listed) if install else set(listed)
    chain: set[str] = set()

    def made(image: str) -> None:  # on an install, for its purge
        if image and image not in theirs and install:
            builds.made(data, image)

    def step(short: str) -> None:
        """A printed id is only a claim, which a RUN can make: the engine must say the
        image's parent is a FROM image or an image already in this build's chain."""
        try:  # an image with no parent has no such field, so the engine refuses
            said = docker("image", "inspect", "--format", "{{.Id}} {{.Parent}}", short)
            made_id, parent = said.stdout.split()
        except (subprocess.CalledProcessError, ValueError):
            return
        roots = bases(file)
        if (parent in chain or parent in roots) and made_id not in roots:
            chain.add(made_id)
            made(made_id)

    docker(*argv, str(context or file.parent), step=step)
    # Not what the build prints: with no attestation, buildx on the containerd image
    # store prints the digest of the image's config, which is not its id.
    digest = docker("image", "inspect", "--format", "{{.Id}}", tag).stdout.strip()
    made(digest)
    return digest


FROM = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", re.I | re.M)


def bases(file: Path) -> set[str]:
    """The images a Dockerfile's FROM lines name, by id, but not its own stages."""
    stages, found = set(), set()
    text = file.read_bytes().decode(errors="replace")  # Docker takes any bytes
    for ref, stage in FROM.findall(text):
        if ref.lower() not in stages:
            found.add(image_id(ref))
        stages.add(stage.lower())
    return found - {""}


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


def missing(digest: str, label: str, run: str) -> list[str]:
    argv = ["create", "--pull", "never", "--network", "none", "--label", label]
    argv += ["--name", f"hostbox-check-{run}"]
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


SPILL = (
    "the image declares VOLUME {0}: a machine gets a tmpfs of 64 MiB there, empty at "
    "each start and counted against its memory; keep what must last under /data"
)


def declared(digest: str) -> tuple[list[str], list[str]]:
    said = "{{json .Config.Volumes}}\t{{json .Config.Healthcheck}}"
    found = docker("image", "inspect", "--format", said, digest).stdout
    volumes, check = found.strip("\n").split("\t")
    paths = sorted(json.loads(volumes) or {})
    refused = [f"it declares VOLUME {p}, which would {why}" for p in paths
               if (why := unfit(p))]  # fmt: skip
    notes = [SPILL.format(p) for p in paths if clean(p) not in OWN_MOUNTS]
    if (json.loads(check) or {}).get("Test", ["NONE"]) != ["NONE"]:
        notes.append("the image declares a HEALTHCHECK, which no machine runs")
    return notes, refused


def build(
    template_id: str, folder: str | None = None, dockerfile: Path | None = None,
    run: str = "", keep: bool = False,
) -> str:  # fmt: skip
    tag, label = f"hostbox-template-{template_id}", f"hostbox.template={template_id}"
    noted, run = bool(run), run or uuid.uuid4().hex
    one = f"hostbox-candidate-{template_id}:{run}"
    digest = image(folder or template_id, one, label, dockerfile)
    try:
        notes, refused = declared(digest)
        if lacking := missing(digest, label, run) + refused:
            raise Refused(f"{'; and '.join(lacking)}, so this is not a template")
        for note in notes:
            print(f"hostbox: {note}", file=sys.stderr)
        if keep:
            return digest
        tags = [f"{tag}:latest", f"{tag}:{digest.removeprefix('sha256:')[:12]}"]
        def give() -> None:
            for each in tags:
                docker("tag", digest, each)
        if noted and (RELEASE / "manifest.json").is_file():
            builds.note(dirs().data, tags, digest, image_id, give)
        else:
            give()
    finally:
        if not keep:
            docker("rmi", one)
    return digest


def gone(*argv: str) -> bool:
    try:
        docker(*argv)
    except subprocess.CalledProcessError as why:
        return "No such" in str(why.stderr)
    except FileNotFoundError:
        return True  # with no Docker here, nothing of the run's is in an engine
    return True


def untag(*tags: str) -> None:
    for tag in tags:
        with suppress(subprocess.CalledProcessError, FileNotFoundError):
            docker("rmi", tag)


def tools(context: Path = TEMPLATES, tag: str = "hostbox-export-tools") -> str:
    # From the whole folder, for base's snapshot.sh, so no local base is needed.
    label = "hostbox.tools=export"
    return image("export", tag, label, context / "export/Dockerfile", context)


def volume_name(ref: str) -> str:
    """The labels a Firecracker host reads from a rootfs, in its 16-byte ext4 volume
    name, because a rootfs carries no image labels."""
    argv = ["image", "inspect", "--format", "{{json .Config.Labels}}"]
    labels = json.loads(docker(*argv, ref).stdout) or {}
    mem = labels.get("hostbox.min_mem_mib", "256")
    if not (mem.isascii() and mem.isdecimal() and 256 <= int(mem) < 10**6):
        raise Refused(f"its label hostbox.min_mem_mib, {mem!r}, is not 256 to 999999")
    vcpus = labels.get("hostbox.vcpus", "1")
    if not (vcpus.isascii() and vcpus.isdecimal() and int(vcpus) >= 1):
        raise Refused(f"its label hostbox.vcpus, {vcpus!r}, is not a whole number")
    desktop = ":d" if labels.get("hostbox.desktop") == "true" else ""
    name = f"hostbox:{int(mem)}{desktop}" + (f":{int(vcpus)}" * (int(vcpus) > 1))
    if len(name) > 16:
        raise Refused(f"its labels make the volume name {name}, over 16 bytes")
    return name


def stamp(ref: str) -> tuple[str, str]:
    """The image's creation time and a UUID from its id, which the export gives the
    root in place of the time and random ids, so one image is one root."""
    argv = ["image", "inspect", "--format", "{{.Created}} {{.Id}}", ref]
    created, image = docker(*argv).stdout.split()
    when = datetime.fromisoformat(re.sub(r"\.\d+", "", created).replace("Z", "+00:00"))
    return str(max(int(when.timestamp()), 0)), str(uuid.UUID(image[7:39]))


def export(
    template_id: str, agent: Path, output: Path, helper: str = "", ref: str = "",
    run: str = "",
) -> None:  # fmt: skip
    if not helper and not (TEMPLATES / "export" / "Dockerfile").is_file():
        raise Refused("template export needs a checkout of hostbox, for its tools")
    ref = ref or f"hostbox-template-{template_id}"
    label, name = f"hostbox.template={template_id}", volume_name(ref)
    helper = helper or tools()
    run = run or uuid.uuid4().hex
    argv = ["docker", "create", "--pull", "never", "--label", label]
    argv += ["--name", f"hostbox-source-{run}", ref]
    created = subprocess.run(argv, check=True, capture_output=True, text=True)
    container = created.stdout.strip()
    output = output.resolve()
    one = f"hostbox-export-{run}"
    argv = ["docker", "run", "--rm", "-i", "--name", one, "--network", "none"]
    argv += ["--label", label, "-v", f"{agent.resolve()}:/in/agent:ro"]
    argv += ["-v", f"{output.parent}:/out"]
    argv += [helper, output.name, f"{os.getuid()}:{os.getgid()}", name, *stamp(ref)]
    try:
        reader = ["docker", "export", container]
        with subprocess.Popen(reader, stdout=subprocess.PIPE) as tree:
            subprocess.run(argv, stdin=tree.stdout, check=True)
        if tree.returncode:
            raise subprocess.CalledProcessError(tree.returncode, tree.args)
    finally:  # Killing `docker run` leaves its container running.
        subprocess.run(["docker", "rm", "-f", one], capture_output=True)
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


def size(bytes: int | None) -> str:
    if bytes is None:
        return "size unknown"
    return f"{bytes / 2**30:.1f} GiB" if bytes >= 2**30 else f"{bytes / 2**20:.0f} MiB"


def listed(args) -> None:
    with closing(Client.from_env()) as client:
        answer = client.request("GET", "/v1/templates")
    rows = [(
        x["id"], x["version"], size(x["bytes"]), f"{x['minMemMiB']} MiB min",
        "unused" if not x["machines"] + x["snapshots"] else
        f"used by {counted(x['machines'], 'machine')}, "
        f"{counted(x['snapshots'], 'snapshot')}",
        *["before this install"] * bool(x.get("beforeInstall")),
    ) for x in answer["templates"]]  # fmt: skip
    wide = max((len(row[0]) for row in rows), default=0)
    lines = ["  ".join((row[0].ljust(wide), *row[1:])) for row in rows]
    show(args, answer, "\n".join(lines) or "No templates.")


def run(_client, args) -> int | None:
    if args.action == "ls":
        return listed(args)
    if args.action == "export":
        try:
            export(args.template, args.agent, args.output)
        except Refused as why:
            print(f"hostbox: {args.template}: {why}", file=sys.stderr)
            return 1
    elif args.action == "install":
        return fetch(args.template)
    else:
        return built(args.template, args.dockerfile)


def verified(entry: dict[str, str]) -> bytes:
    """A file of the release, read once and checked, so what is used is what matched."""
    data = (RELEASE / entry["file"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise Refused(f"{RELEASE / entry['file']} does not match the release manifest")
    return data


@contextmanager
def carried(template_id: str, load: bool = False) -> Iterator[Path]:
    """The Dockerfile of one of hostbox's templates, from a checkout, or on an install
    from the release's sources, checked against its manifest and unpacked apart."""
    if (TEMPLATES / template_id / "Dockerfile").is_file():
        yield TEMPLATES / template_id / "Dockerfile"
        return
    try:
        manifest = json.loads((RELEASE / "manifest.json").read_text())
    except FileNotFoundError:
        manifest = {}
    entry = manifest.get("sources", {}).get(template_id)
    if template_id in manifest.get("templates", {}):
        said = f"run sudo hostbox template install {template_id}"
        raise Refused(f"this release carries {template_id} built: {said}")
    if entry is None:
        where = "this release" if manifest else "this hostbox"
        raise Refused(
            f"{where} carries no sources for template {template_id}; build one "
            "from a Dockerfile of yours with --dockerfile PATH"
        )
    data = verified(entry)
    version = manifest.get("templates", {}).get("base", {}).get("version")
    if not re.fullmatch(r"[0-9a-f]{12}", str(version)):
        raise Refused(f"{RELEASE / 'manifest.json'} names no base to build on")
    base = released_base(version, load)
    said = f"Building {template_id} from this release's sources on base {version}"
    print(f"{said}, fetching what its Dockerfile pins.", file=sys.stderr)
    with TemporaryDirectory() as folder:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(folder, filter="data")
        file = Path(folder) / template_id / "Dockerfile"
        file.write_text(BARE.sub(rf"\g<1>{base}", file.read_text()))
        yield file


BARE = re.compile(r"^(FROM\s+(?:--\S+\s+)*)hostbox-template-base(?=\s|$)", re.M | re.I)


def released_base(version: str, load: bool = False) -> str:
    """The base this release's install loaded, never whatever `latest` is now. On
    Firecracker the install loaded none into Docker, so the first build loads it."""
    tag, latest = f"hostbox-template-base:{version}", "hostbox-template-base:latest"
    if not held(tag, version) and load:
        print(f"Loading this release's base {version} into Docker.", file=sys.stderr)
        before = image_id(latest)
        try:  # The load moves `latest`, which Firecracker never reads.
            add_named_template(target(), "base")
        finally:
            docker("tag", before, latest) if before else untag(latest)
    if not held(tag, version):
        said = "the base of this release: run sudo hostbox template install base"
        raise Refused(f"this host lacks base {version}, {said}")
    return tag


def image_id(tag: str) -> str:
    try:
        return docker("image", "inspect", "--format", "{{.Id}}", tag).stdout.strip()
    except subprocess.CalledProcessError:
        return ""


def held(tag: str, version: str) -> bool:
    return image_id(tag).removeprefix("sha256:").startswith(version)


def vm_files() -> tuple[bytes, bytes]:
    """The guest agent and the export tools' sources this release carries, checked."""
    try:
        vm = json.loads((RELEASE / "manifest.json").read_text()).get("vm", {})
    except FileNotFoundError:
        vm = {}
    if not {"agent", "tools"} <= vm.keys():
        raise Refused(NO_TOOLS)
    return verified(vm["agent"]), verified(vm["tools"])


def rooted(
    template_id: str, dockerfile: Path, files: tuple[bytes, bytes], run: str
) -> str:
    """Built and exported under tags only this run uses, so no tag it had moves."""
    (agent, sources), box = files, target()
    candidate = f"hostbox-candidate-{template_id}:{run}"
    helper = f"hostbox-export-tools:{run}"
    try:
        build(template_id, dockerfile=dockerfile, run=run, keep=True)
        with TemporaryDirectory(prefix=f".export-{run}", dir=box.at(DATA)) as folder:
            work = Path(folder)
            (work / "agent").write_bytes(agent)
            (work / "agent").chmod(0o755)
            with tarfile.open(fileobj=io.BytesIO(sources)) as archive:
                archive.extractall(work / "tools", filter="data")
            made = tools(work / "tools", helper)
            export(template_id, work / "agent", work / "root", made, candidate, run)
            digest = add_rootfs(box, template_id, work / "root")
    finally:
        untag(candidate, helper)
    said = f"Template {template_id} {digest[:12]} is on this host, for Firecracker."
    print(said, file=sys.stderr)
    reclaim(box, template_id)
    return f"sha256:{digest}"


def reclaim(box: Box, template_id: str, what: str = "root") -> None:
    """The older versions of this template that nothing names go, through hostboxd,
    which alone knows what a create is about to name."""
    try:
        with closing(owner(box)) as client:
            answer = client.gc(templates=[template_id])
            kept = staying(client, answer, [template_id])
    except (HostboxError, OSError) as why:
        print(
            f"Removed no older {what} of {template_id}, since "
            f"{getattr(why, 'message', why)}. Once hostboxd runs, sudo hostbox admin "
            "gc --templates --yes removes each that no machine and no snapshot names.",
            file=sys.stderr,
        )  # fmt: skip
        return
    gone = freed(answer["removed"]["templates"]) + kept
    print("\n".join(gone or [f"No older {what} to remove."]), file=sys.stderr)


def built(template_id: str, dockerfile: Path | None) -> int:
    try:
        vm_host, make = saved_config(target()).get("runtime") == "firecracker", build
        if vm_host:
            as_root()
            make = partial(rooted, files=vm_files())
        with (
            nullcontext(dockerfile.resolve()) if dockerfile
            else carried(template_id, vm_host)
        ) as file, builds.recorded(dirs().data, template_id, gone) as run:  # fmt: skip
            print(make(template_id, dockerfile=file, run=run))
        if not vm_host and (RELEASE / "manifest.json").is_file():
            reclaim(target(), template_id, "version")
    except OSError as why:  # with no Docker, or a data directory it cannot write
        said = NO_DOCKER.format(template_id) if why.filename == "docker" else why
        print(f"hostbox: {said}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as why:
        print(f"hostbox: docker {why.cmd[1]} failed: {why.stderr}", file=sys.stderr)
        return 1
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    return 0
