import asyncio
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
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from hostbox.cli.commands import counted, freed, show, staying
from hostbox.cli.host import STOPPED, as_root, owner, target
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import dirs
from hostbox.egress import docker as egress
from hostbox.host import builds
from hostbox.host.box import Box
from hostbox.host.install import add_named_template, saved_config
from hostbox.host.own import DATA
from hostbox.host.plan import Refused
from hostbox.host.release import Release, add_rootfs
from hostbox.runtime.docker import (
    OWN_MOUNTS,
    VOLUMES_MOST,
    Unwalked,
    clean,
    linked,
    unfit,
)
from hostbox.runtime.docker_socket import Engine

USERS = {"agent": "1000", "init": "1001", "desktop": "1002"}
PASSWD, PROCESS_1 = "/etc/hostbox/passwd", "/usr/local/bin/hostbox-init"
JOB = "/usr/local/bin/hostbox-job"
ENV_MOST = 2**20  # of the image's Env, what the guest agent reads
REFUSED = 3  # the export tools' exit for a tree that makes no root that boots
SHIPPED = {
    PROCESS_1: "1c97218cd4dc2d4c16d9cd2b2cd18a27cf4a828b59761efee0f1962417eff983",
    JOB: "94596db732053407f5e0f72a3265096a9c811f96d5c239a1a7fab26d6576f2e4",
}
NO_DOCKER = (
    "template build needs Docker, which this host lacks: install Docker's engine, or "
    "on a Docker host, from a checkout of hostbox with the guest agent built, run "
    "hostbox template build {0} and hostbox template export {0} for this host's "
    "/var/lib/hostbox/templates as {0}-<sha256>.ext4, and the .hosts file it writes "
    "beside the root, if any, as {0}-<sha256>.hosts"
)
NO_TOOLS = (
    "this release carries no export tools and guest agent, which a release built with "
    "HOSTBOX_KERNEL and HOSTBOX_AGENT does; install one, or make the root filesystem "
    "on a Docker host from a checkout with hostbox template export"
)
ROLE = {PROCESS_1: "process 1", JOB: "the jobs helper"}
LINKED = (  # as the export tools say it
    "it declares VOLUME {0}, and {1} is a link to {2} in the image, which the guest "
    "agent would not mount through, so this is not a template: declare the folder the "
    "link names"
)
TEMPLATES = Path(__file__).parents[2] / "templates"
# On an install, the release this hostbox came in, which carries the templates' sources.
RELEASE = Path(sys.prefix) / "release"


def docker(*argv: str, text: bool = True, step=None) -> subprocess.CompletedProcess:
    """With `step`, each line the build prints goes there as it prints it: the legacy
    builder prints a step's image id once it has made it; BuildKit makes none. The
    legacy builder prints a RUN's own output there too, so a failure carries its last
    lines before the engine's own."""
    env = os.environ | {"BUILDX_NO_DEFAULT_ATTESTATIONS": "1"}
    if step is None:
        return subprocess.run(
            ["docker", *argv], check=True, capture_output=True, text=text, env=env
        )
    last = deque(maxlen=10)
    with TemporaryFile() as said:
        pipe = subprocess.PIPE
        with subprocess.Popen(["docker", *argv], stdout=pipe, stderr=said, env=env,
                              text=True, preexec_fn=dies_with_us) as child:  # fmt: skip
            for line in child.stdout:
                step(line.rstrip())
                last.append(line)
        said.seek(0)
        err = said.read().decode(errors="replace")
    if child.returncode:
        err = "".join(last) + err
        raise subprocess.CalledProcessError(child.returncode, child.args, "", err)
    return subprocess.CompletedProcess(child.args, 0, "", err)


STEP = re.compile(r" ---> ([0-9a-f]{12})")
HEAD = re.compile(r"Step \d+/\d+ : (\w+)")
INFO, MADE = "{{.SystemTime}}", "{{.Created}} {{.Parent}}"  # the engine's own clock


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
    base: str | None = None,
    pulls: str = "",
) -> str:
    """`pulls` names the pinned base of an image of hostbox's own, which hostbox
    pulls itself where the engine lacks it, and on an install records as pulled as
    soon as the pull ends, where the engine held no image of its id before."""
    file = dockerfile or TEMPLATES / folder / "Dockerfile"
    # BuildKit runs no container of the engine's, and takes --force-rm as a no-op.
    argv = ["build", "--force-rm", "-t", tag, "--label", label, "-f", str(file)]
    argv += ["--build-arg", f"{ARG}={base}"] if base else []
    listed = docker("images", "-a", "-q", "--no-trunc").stdout.split()
    data, install = dirs().data, (RELEASE / "manifest.json").is_file()
    if pulls and not image_id(pulls):
        docker("pull", "--quiet", pulls)
        if install and (pulled := image_id(pulls)) and pulled not in listed:
            builds.pulled(data, pulled)
    theirs = builds.before(data, label, listed) if install else set(listed)
    known = image_id(base or BASE)  # the base hostbox passes, known without output
    try:
        began = datetime.fromisoformat(docker("info", "--format", INFO).stdout.strip())
    except ValueError:  # with no clock, no step on a printed base is the build's
        began = datetime.max.replace(tzinfo=UTC)
    chain, fresh, roots, resolving = set(), set(), set(), False

    def made(image: str) -> None:  # on an install, for its purge
        if image and image not in theirs and install:
            builds.made(data, image)

    def step(line: str) -> None:
        """A printed line is only a claim, which a RUN can make, so the engine decides.
        An image is the build's when its parent is the base hostbox passes or an image
        already taken on it; or when its parent is a stage's base, which only a printed
        FROM step's line names and so is never the build's, or an image taken on one,
        and the engine's clock had passed the build's start when the image was made."""
        nonlocal resolving
        if head := HEAD.match(line):
            resolving = head[1].upper() == "FROM"
        if not (found := STEP.fullmatch(line)):
            return
        if resolving:
            roots.add(image_id(found[1]) or "-")
            resolving = False
            return
        try:  # an image with no parent has no such field, so the engine refuses
            said = docker("image", "inspect", "--format", f"{{{{.Id}}}} {MADE}",
                          found[1]).stdout  # fmt: skip
            made_id, created, parent = said.split()
            new = datetime.fromisoformat(created) >= began
        except (subprocess.CalledProcessError, ValueError):
            return
        if made_id in roots or made_id == known:
            return
        if parent == known or parent in chain:
            chain.add(made_id)
        elif (parent in roots or parent in fresh) and new:
            fresh.add(made_id)
        else:
            return
        made(made_id)

    docker(*argv, str(context or file.parent), step=step)
    # Not what the build prints: with no attestation, buildx on the containerd image
    # store prints the digest of the image's config, which is not its id.
    digest = docker("image", "inspect", "--format", "{{.Id}}", tag).stdout.strip()
    made(digest)
    return digest


ARG, BASE = "HOSTBOX_BASE", "hostbox-template-base"  # the argument names the base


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


def through(container: str, paths: list[str]) -> tuple | None:
    """The runtime's walk of declared paths, with a loop of its own, since a build can
    be called from one."""
    with ThreadPoolExecutor(1) as one:
        try:
            return one.submit(asyncio.run, linked(Engine(), container, paths)).result()
        except Unwalked as error:  # never taken as "no link"
            raise Refused(
                f"its declared volumes could not be checked for links, since {error}: "
                "the build's docker and hostbox must use one engine"
            ) from error


def missing(digest: str, label: str, run: str, paths: list[str] = ()) -> list[str]:
    argv = ["create", "--pull", "never", "--network", "none", "--label", label]
    argv += ["--name", f"hostbox-check-{run}"]
    container = docker(*argv, "--entrypoint", PROCESS_1, digest).stdout.strip()
    try:
        passwd = copied(container, PASSWD)
        files = {path: copied(container, path) for path in SHIPPED}
        link = through(container, paths) if paths else None
    finally:
        docker("rm", "--volumes", container)
    if link:  # the engine would mount through it, and the guest agent would not
        raise Refused(LINKED.format(*link[:3]))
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
    "the image declares VOLUME {0}: a machine gets a tmpfs of 64 MiB there on Docker "
    "and on Firecracker, empty at each start and counted against its memory; keep what "
    "must last under /data"
)


def declared(digest: str) -> tuple[list[str], list[str], list[str]]:
    said = "{{json .Config.Volumes}}\t{{json .Config.Healthcheck}}"
    found = docker("image", "inspect", "--format", said, digest).stdout
    volumes, check = found.strip("\n").split("\t")
    paths = sorted(json.loads(volumes) or {})
    refused = [f"it declares VOLUME {p}, which would {why}" for p in paths
               if (why := unfit(p))]  # fmt: skip
    notes = [SPILL.format(p) for p in paths if clean(p) not in OWN_MOUNTS]
    if len(notes) > VOLUMES_MOST:
        most = f"more than the {VOLUMES_MOST} a machine mounts"
        refused.append(f"it declares {len(notes)} volumes, {most}")
    if (json.loads(check) or {}).get("Test", ["NONE"]) != ["NONE"]:
        notes.append("the image declares a HEALTHCHECK, which no machine runs")
    return notes, refused, paths


def build(
    template_id: str, folder: str | None = None, dockerfile: Path | None = None,
    run: str = "", keep: bool = False, base: str | None = None,
) -> str:  # fmt: skip
    tag, label = f"hostbox-template-{template_id}", f"hostbox.template={template_id}"
    noted, run = bool(run), run or uuid.uuid4().hex
    one = f"hostbox-candidate-{template_id}:{run}"
    digest = image(folder or template_id, one, label, dockerfile, base=base)
    try:
        notes, refused, paths = declared(digest)
        if lacking := missing(digest, label, run, paths) + refused:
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
    label, file = "hostbox.tools=export", context / "export/Dockerfile"
    base = re.match(r"FROM (\S+)\n", file.read_text())
    return image("export", tag, label, file, context, pulls=base[1] if base else "")


def label_number(value: str) -> int:
    """Zero is invalid for both memory and CPU count."""
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:  # More digits than Python accepts.
            pass
    return 0


def volume_name(ref: str) -> str:
    """The labels a Firecracker host reads from a rootfs, in its 16-byte ext4 volume
    name, because a rootfs carries no image labels."""
    argv = ["image", "inspect", "--format", "{{json .Config.Labels}}"]
    labels = json.loads(docker(*argv, ref).stdout) or {}
    mem = labels.get("hostbox.min_mem_mib", "256")
    if not 256 <= (memory := label_number(mem)) < 10**6:
        raise Refused(f"its label hostbox.min_mem_mib, {mem!r}, is not 256 to 999999")
    vcpus = labels.get("hostbox.vcpus", "1")
    if not (count := label_number(vcpus)):
        raise Refused(f"its label hostbox.vcpus, {vcpus!r}, is not a whole number")
    desktop = ":d" if labels.get("hostbox.desktop") == "true" else ""
    name = f"hostbox:{memory}{desktop}" + (f":{count}" if count > 1 else "")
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


def image_env(ref: str) -> bytes:
    """The image's `Env`, which the export writes into the root, since a root carries
    no image config, and no more than the guest agent reads."""
    argv = ["image", "inspect", "--format", "{{json .Config.Env}}", ref]
    env = json.dumps(json.loads(docker(*argv).stdout) or [], ensure_ascii=False)
    env = env.encode()
    if len(env) > ENV_MOST:
        why = f"over the {ENV_MOST} a Firecracker root carries"
        raise Refused(f"its Env is {len(env)} bytes as JSON, {why}")
    return env


def image_hosts(ref: str) -> bytes:
    """The hosts of the image's label, each once, as a JSON array, which the build puts
    beside the root, where the host reads them, and nothing where it lists none."""
    argv = ["image", "inspect", "--format", "{{json .Config.Labels}}", ref]
    said = (json.loads(docker(*argv).stdout) or {}).get(egress.HOSTS, "[]")
    if (hosts := egress.listed(said)) is None:
        why = "is not a JSON array of exact lower-case host names"
        raise Refused(f"its label {egress.HOSTS}, {said!r}, {why}")
    if len(listed := json.dumps(list(hosts)).encode()) > egress.HOSTS_MOST:
        most = f"over the {egress.HOSTS_MOST} a Firecracker host reads"
        many = f"lists {len(hosts)} hosts, {len(listed)} bytes as JSON"
        raise Refused(f"its label {egress.HOSTS} {many}, {most}")
    return listed if hosts else b""


def image_volumes(ref: str) -> list[str]:
    """The paths the image declares a volume at, but hostbox's own mounts, at each of
    which the guest agent mounts the tmpfs a Docker machine gets."""
    argv = ["image", "inspect", "--format", "{{json .Config.Volumes}}", ref]
    paths = {clean(path) for path in json.loads(docker(*argv).stdout) or {}}
    return sorted(paths - set(OWN_MOUNTS))


def export(
    template_id: str, agent: Path, output: Path, helper: str = "", ref: str = "",
    run: str = "",
) -> None:  # fmt: skip
    if not helper and not (TEMPLATES / "export" / "Dockerfile").is_file():
        raise Refused("template export needs a checkout of hostbox, for its tools")
    ref = ref or f"hostbox-template-{template_id}"
    label, name = f"hostbox.template={template_id}", volume_name(ref)
    env, hosts, volumes = image_env(ref), image_hosts(ref), image_volumes(ref)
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
    given = {"env.json": env, "volumes.json": json.dumps(volumes).encode()}
    files = {name: output.parent / f".{run}-{name}" for name in given}
    argv += [arg for name in files for arg in ("-v", f"{files[name]}:/in/{name}:ro")]
    argv += [helper, output.name, f"{os.getuid()}:{os.getgid()}", name, *stamp(ref)]
    argv += volumes
    try:
        for name, file in files.items():
            file.write_bytes(given[name])
        reader = ["docker", "export", container]
        with subprocess.Popen(reader, stdout=subprocess.PIPE) as tree:
            said = subprocess.run(argv, stdin=tree.stdout, stderr=subprocess.PIPE,
                                  text=True, errors="replace")  # fmt: skip
        if said.returncode == REFUSED:  # what the image's tree makes of a path
            raise Refused(said.stderr.strip().rpartition("refused: ")[2])
        said.check_returncode()
        if tree.returncode:
            raise subprocess.CalledProcessError(tree.returncode, tree.args)
        if hosts:
            output.with_suffix(".hosts").write_bytes(hosts)
        else:
            output.with_suffix(".hosts").unlink(missing_ok=True)
    finally:  # Killing `docker run` leaves its container running.
        subprocess.run(["docker", "rm", "-f", one], capture_output=True)
        # With the anonymous volume the create made for each path the image declares.
        rm = ["docker", "rm", "-v", container]
        subprocess.run(rm, check=True, capture_output=True)
        for file in files.values():
            file.unlink(missing_ok=True)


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


LISTS_HOSTS = ("agent",)  # hostbox's own templates whose image's label lists hosts
UNLISTED = (
    "{0} {1} was built before a build listed its hosts beside its root, so an "
    "allowlist machine from it reaches none of them: run "
    "sudo hostbox template build {0}"
)


def unlisted(templates: list[dict], host: Callable[[], dict]) -> list[str]:
    """The newest version of each of hostbox's own templates that lists hosts, where it
    lists none: on Firecracker, a root built before the build wrote them beside it."""
    newest = {x["id"]: x for x in templates}  # listed oldest first
    bare = [x for id, x in newest.items() if id in LISTS_HOSTS and not x["egressHosts"]]
    if not bare or (host().get("runtime") or {}).get("kind") != "firecracker":
        return []
    return [UNLISTED.format(x["id"], x["version"]) for x in bare]


def listed(args) -> None:
    with closing(Client.from_env()) as client:
        answer = client.request("GET", "/v1/templates")
        notes = unlisted(answer["templates"], lambda: client.request("GET", "/v1/host"))
    rows = [(
        x["id"], x["version"], size(x["bytes"]), f"{x['minMemMiB']} MiB min",
        "unused" if not x["machines"] + x["snapshots"] else
        f"used by {counted(x['machines'], 'machine')}, "
        f"{counted(x['snapshots'], 'snapshot')}",
        *["before this install"] * bool(x.get("beforeInstall")),
    ) for x in answer["templates"]]  # fmt: skip
    wide = max((len(row[0]) for row in rows), default=0)
    lines = ["  ".join((row[0].ljust(wide), *row[1:])) for row in rows]
    show(args, answer, "\n".join(lines + notes) or "No templates.")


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


def carried(template_id: str, load: bool = False) -> tuple[Path | bytes, str | None]:
    """The Dockerfile of one of hostbox's templates from a checkout, or on an install
    the release's sources for it, checked against its manifest, and the base it names
    through the build argument."""
    if (TEMPLATES / template_id / "Dockerfile").is_file():
        return TEMPLATES / template_id / "Dockerfile", None
    manifest = release_manifest()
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
    version = base_version(manifest)
    if version is None:
        raise Refused(f"{RELEASE / 'manifest.json'} names no base to build on")
    base = released_base(version, load)
    said = f"Building {template_id} from this release's sources on base {version}"
    print(f"{said}, fetching what its Dockerfile pins.", file=sys.stderr)
    return data, base


@contextmanager
def unpacked(template_id: str, source: Path | bytes, run: str) -> Iterator[Path]:
    """Sources in the folder the run's record names, which a build killed here leaves
    for the next build or a purge to remove."""
    if isinstance(source, Path):
        yield source
        return
    with TemporaryDirectory(prefix=f".export-{run}", dir=dirs().data) as folder:
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(folder, filter="data")
        yield Path(folder) / template_id / "Dockerfile"


def release_manifest() -> dict:
    try:
        return json.loads((RELEASE / "manifest.json").read_text())
    except FileNotFoundError:
        return {}


def base_version(manifest: dict) -> str | None:
    version = manifest.get("templates", {}).get("base", {}).get("version")
    if not re.fullmatch(r"[0-9a-f]{12}", str(version)):
        return None
    release = Release(RELEASE, manifest.get("version", ""), manifest["templates"], {})
    return release.engine_version("base", lambda argv: docker(*argv[1:]).stdout)


def owners_base(vm_host: bool) -> str | None:
    """This release's base, for an owner's Dockerfile to name through the argument. On
    Firecracker it is loaded first; on Docker nothing is checked, so a file that names
    no argument builds as it always has."""
    if not (version := base_version(release_manifest())):
        return None
    base = released_base(version, load=True) if vm_host else f"{BASE}:{version}"
    print(f"Passing {ARG}={base}, this release's base.", file=sys.stderr)
    return base


NAME_IT = (
    f"\nOn Firecracker the build keeps no {BASE}:latest. Name this release's base, "
    f"which every build passes as a build argument, with:\n  ARG {ARG}={BASE}\n"
    f"  FROM ${ARG}"
)


def released_base(version: str, load: bool = False) -> str:
    """The base this release's install loaded, never whatever `latest` is now. On
    Firecracker the install loaded none into Docker, so the first build loads it."""
    tag = f"hostbox-template-base:{version}"
    if not held(tag, version) and load:  # under this tag alone, so `latest` stays
        print(f"Loading this release's base {version} into Docker.", file=sys.stderr)
        add_named_template(target(), "base", tag)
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
    template_id: str, dockerfile: Path, files: tuple[bytes, bytes], run: str,
    base: str | None = None,
) -> str:  # fmt: skip
    """Built and exported under tags only this run uses, so no tag it had moves."""
    (agent, sources), box = files, target()
    candidate = f"hostbox-candidate-{template_id}:{run}"
    helper = f"hostbox-export-tools:{run}"
    try:
        image = build(template_id, dockerfile=dockerfile, run=run, keep=True, base=base)
        with TemporaryDirectory(prefix=f".export-{run}", dir=box.at(DATA)) as folder:
            work = Path(folder)
            (work / "agent").write_bytes(agent)
            (work / "agent").chmod(0o755)
            with tarfile.open(fileobj=io.BytesIO(sources)) as archive:
                archive.extractall(work / "tools", filter="data")
            made = tools(work / "tools", helper)
            export(template_id, work / "agent", work / "root", made, candidate, run)
            digest = add_rootfs(box, template_id, work / "root")
        with suppress(subprocess.CalledProcessError):  # the root is in place
            kept(f"hostbox-candidate-{template_id}", image)
            kept("hostbox-export-tools", made)
    finally:
        untag(candidate, helper)
    said = f"Template {template_id} {digest[:12]} is on this host, for Firecracker."
    print(said, file=sys.stderr)
    reclaim(box, template_id)
    return f"sha256:{digest}"


def kept(repo: str, image: str) -> None:
    """The image under `repo:kept` until the next build, recorded for the purge, since
    the legacy builder's cache is the step images under an image the engine keeps; the
    one the tag named before goes, with the steps only it used."""
    tag, before = f"{repo}:kept", image_id(f"{repo}:kept")
    builds.note(dirs().data, [tag], image, image_id, partial(docker, "tag", image, tag))
    if before in ("", image):
        return
    # By id the engine takes an image's last tag with it, so only one that has none.
    tags = docker("image", "inspect", "--format", builds.COUNT, before).stdout.strip()
    if tags == "0":
        untag(before)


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
            f"{getattr(why, 'message', why)}. Once hostboxd runs, verify the host "
            "and review unused templates with hostbox admin gc --templates.",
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
        mine = dockerfile and (dockerfile.resolve(), owners_base(vm_host))
        source, base = mine or carried(template_id, vm_host)
        with (
            builds.recorded(dirs().data, template_id, gone) as run,
            unpacked(template_id, source, run) as file,
        ):
            print(make(template_id, dockerfile=file, run=run, base=base))
        if not vm_host and (RELEASE / "manifest.json").is_file():
            reclaim(target(), template_id, "version")
    except OSError as why:  # with no Docker, or a data directory it cannot write
        said = NO_DOCKER.format(template_id) if why.filename == "docker" else why
        print(f"hostbox: {said}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as why:
        said, step = why.stderr, why.cmd[1]
        if vm_host and dockerfile and step == "build" and BASE in said:
            said += NAME_IT
        print(f"hostbox: docker {step} failed: {said}", file=sys.stderr)
        return 1
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    return 0
