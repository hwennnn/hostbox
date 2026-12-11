#!/bin/sh
# The owner's journey against an installed host, with the hostbox CLI on PATH alone.
set -u

usage() {
    cat <<'EOF'
usage: scripts/journey.sh [--ssh-config FILE] [--port N] [--owner] [--desktop | --browser | --takeover | --keep NAME | --check NAME] SSH-TARGET
Drives the host as its owner does, over SSH, in a client home of its own: one line
a step, ok or FAILED, with its time; it stops at the first failure, after cleaning up.
  connect     hostbox connect ssh://SSH-TARGET
  token       an agent token for MCP, and one of scope all for the allowlist machine
  create      a machine with a 1 GiB disk
  exec        a command's output comes back
  file        push a file, pull it back, the same bytes
  restart     stop, start, the file is still there
  snapshot    stop, snapshot, change the file, a machine from the snapshot has the old one
  secret      a secret stored on the host through the client
  allowlist   pypi.org answers with the secret; example.com, 169.254.169.254 and the
              host's port N (default 80) do not, and the secret is not in the guest
  mcp         hostbox mcp lists its tools, creates a machine, execs, deletes it
  delete      deletes every machine, snapshot, secret, and token it made
--desktop runs connect, token, and delete, and between them, in place of the rest, the
agent's desktop journey on hostbox mcp alone: tests/journey/desktop_journey.py, whose
steps print their own lines and the time from create to the first click landing.
--browser does so with tests/journey/browser_journey.py, the browser by reference; it
opens desktop_view's loopback link only when SSH-TARGET is this computer.
--takeover does so with tests/journey/takeover_journey.py: the agent asks for a person,
who opens desktop_view's link here, takes control, types a password and 120 timed
keys, and hands back, and the agent sends the form; each step prints its times.
It removes only what it made, by the name it recorded, and its last line says what it
made and removed. Its paired token is the one live token, unused just after connect,
that its first call with that token marks used.
--keep NAME leaves the first machine running as NAME with a known file, and --check
NAME starts it if it is stopped and reads the file. --ssh-config FILE goes to ssh -F.
connect, token, secret, and delete run sudo hostbox on the host through the client
over SSH. Where sudo there wants a password, the client asks for it on each call:
11 times a journey, 8 with --check, and a step's time includes the typing. --owner
connects with hostbox connect --owner, so sudo asks once, at connect, and the rest
go through the owner credential, which hostbox hosts rm revokes and forgets last.
Its home has no keychain of its own, so on a Mac the credential is kept in the
0600 file under that home, and connect says which store kept it.
EOF
}

config="" port=80 keep="" check="" owner="" desktop="" name=""
while [ $# -gt 1 ]; do
    case "$1" in
    --owner) owner=--owner && shift && continue ;;
    --desktop) desktop=desktop name=jr-desk && shift && continue ;;
    --browser) desktop=browser name=jr-web && shift && continue ;;
    --takeover) desktop=takeover name=jr-take && shift && continue ;;
    --ssh-config) config=$2 ;;
    --port) port=$2 ;;
    --keep) keep=$2 ;;
    --check) check=$2 ;;
    *) break ;;
    esac
    shift 2
done
case "${1:-}" in "" | -h | --help) usage && exit 0 ;; esac
target=$1
command -v hostbox >/dev/null || { echo "journey: no hostbox on PATH" >&2 && exit 2; }

# The client reads its hosts from ~/.hostbox and has no other place to keep them.
home=$(mktemp -d "${TMPDIR:-/tmp}/journey.XXXXXX") && mkdir -p "$home/bin" || exit 2
if [ -n "$config" ]; then
    # A saved ssh:// host opens its own tunnel, so a shared ControlMaster stays out.
    printf '#!/bin/sh\nexec %s -F %s -o ControlMaster=no -o ControlPath=none "$@"\n' \
        "$(command -v ssh)" "$config" >"$home/bin/ssh"
    chmod +x "$home/bin/ssh"
fi
export PATH="$home/bin:$PATH" HOME="$home" XDG_STATE_HOME="$home/.local/state"
unset HOSTBOX_TOKEN HOSTBOX_URL HOSTBOX_HOST
n=$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
nonce=journey-$n
first=${keep:-jr-$n}
own="" all="" secret="" status=0 server="" made="" created="" removed=""
exec 4>&1

now() { perl -MTime::HiRes=time -e 'printf "%.2f", time'; }
step() {
    what=$1 began=$(now)
    shift
    "$@" >"$home/said" 2>&1
    rc=$?
    took=$(awk "BEGIN { printf \"%6.2f\", $(now) - $began }")
    [ "$rc" = 0 ] && echo "ok      ${took}s  $what" && return
    echo "FAILED  ${took}s  $what: $(tr '\n' ' ' <"$home/said" | cut -c1-400)"
    status=1 && exit 1
}
hb() { hostbox "$@"; }
as_all() { HOSTBOX_TOKEN=$all HOSTBOX_HOST=journey hostbox "$@"; }
want() { [ "$1" = "$2" ] || { echo "wanted $2, got $1" && return 1; }; }
track() { made="$made $1 " created="$created $1"; }
gone() { made=$(echo "$made" | sed "s/ $1 / /") removed="$removed $1"; }
first_used() {
    python3 -c 'import json,sys
a, b = ({x["id"]: x for x in json.load(open(p))["tokens"] if not x["revokedAt"]} for p in sys.argv[1:])
print("\n".join(x["name"] for i, x in b.items() if x["lastUsedAt"] and i in a and not a[i]["lastUsedAt"]))' "$@"
}
token_of() { sed -n 's/.*"token": *"\(hba_[A-Za-z0-9_-]*\)".*/\1/p'; }
in_guest() { as_all exec "$1" -- "$2"; }
state_of() { as_all get "$1" --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])'; }

remove() {
    case "$1" in
    machine:*) as_all rm "${1#*:}" --yes ;;
    snap:*) as_all snapshot rm "${1#*:}" --yes ;;
    secret:*) hb secrets rm "${1#*:}" --yes ;;
    token:*) hb token revoke "${1#*:}" ;;
    esac >/dev/null 2>&1
}
drop() { remove "$1" || return 1; gone "$1"; }
cleanup() {
    [ -z "$server" ] || kill "$server" 2>/dev/null
    # The desktop journey writes each record as it happens, so a signal loses none.
    [ ! -f "$home/desktop" ] || while read -r what each; do
        if [ "$what" = made ]; then track "$each"; else gone "$each"; fi
    done <"$home/desktop"
    # Tokens go last, as the others are removed with them.
    for each in $(echo "$made" | tr ' ' '\n' | grep -v '^token:') $(echo "$made" | tr ' ' '\n' | grep '^token:'); do
        [ "$each" != "machine:$keep" ] || { kept="; kept $each" && continue; }
        drop "$each" || { echo "FAILED  cleanup: $each is not removed" && status=1; }
    done
    if [ -n "$owner" ] && [ -f "$home/.hostbox/hosts/journey.toml" ]; then
        if said=$(hb hosts rm journey 2>&1 >/dev/null); then
            removed="$removed owner-credential"
        else
            echo "FAILED  cleanup: the owner credential is not revoked: $said" && status=1
        fi
    fi
    echo "journey: made${created:- nothing}; removed${removed:- nothing}${kept:-}"
    rm -rf "$home"
}
trap 'cleanup; exit $status' EXIT
trap 'status=130; exit 130' INT TERM

connect() {
    # The client lists a host's tokens only once it is saved, so after connect.
    hb connect "ssh://$target" --name journey $owner >/dev/null && hb token ls --json >"$home/before" &&
        hb ls >/dev/null && hb token ls --json >"$home/after" || return 1
    new=$(first_used "$home/before" "$home/after") || return 1
    [ -z "$owner" ] || echo "        the owner credential is kept in the $(sed -n 's/^owner = "\([a-z-]*\):.*/\1/p' \
        "$home/.hostbox/hosts/journey.toml") store" >&4
    case "$new" in paired-*[!A-Za-z0-9-]*) ;; paired-?*) track "token:$new" && return ;; esac
    echo "the tokens first used by the journey's first call are not one paired token, so none is revoked: $(echo "$new" | tr '\n' ' ')"
    return 1
}
tokens() {
    said=$(hb token create "journey-$n" --json) && track "token:journey-$n" || return 1
    own=$(echo "$said" | token_of) && [ -n "$own" ] || return 1
    said=$(hb token create "journey-all-$n" --all --expires 1d --json) && track "token:journey-all-$n" || return 1
    all=$(echo "$said" | token_of) && [ -n "$all" ]
}

check_kept() {
    state=$(state_of "$check")
    echo "note             $check was ${state:-not found}" >&4
    [ "$state" = running ] || as_all start "$check" >/dev/null || return 1
    want "$(in_guest "$check" 'cat /data/home/kept')" "kept by the journey"
}

desktop() {
    said=$(hb token create "journey-two-$n" --json) && track "token:journey-two-$n" || return 1
    case "${target#*@}" in localhost | 127.0.0.1 | ::1) JOURNEY_LOCAL=1 && export JOURNEY_LOCAL ;; esac
    JOURNEY_OWN=$own JOURNEY_ALL=$all JOURNEY_TWO=$(echo "$said" | token_of) HOSTBOX_HOST=journey \
        JOURNEY_RECORD="$home/desktop" python3 "$(dirname "$0")/../tests/journey/${desktop}_journey.py" "$name-$n"
}

if [ -n "$check" ]; then
    step connect connect
    step token tokens
    step "check $check" check_kept
    exit 0
fi

run_exec() { want "$(hb exec "$first" -- "echo $nonce")" "$nonce"; }
create() { hb create --name "$first" --disk-gib 1 --fail-fast >/dev/null && track "machine:$first"; }
file() {
    echo "$nonce" >"$home/sent"
    hb push "$first" "$home/sent" /data/home/journey.txt >/dev/null &&
        hb pull "$first" /data/home/journey.txt "$home/back" >/dev/null &&
        cmp "$home/sent" "$home/back"
}
restart() {
    hb stop "$first" >/dev/null && hb start "$first" >/dev/null &&
        want "$(hb exec "$first" -- 'cat /data/home/journey.txt')" "$nonce"
}
snapshot() {
    hb stop "$first" >/dev/null || return 1
    hb snapshot save "$first" --name "jr-snap-$n" >/dev/null && track "snap:jr-snap-$n" || return 1
    hb start "$first" >/dev/null && hb exec "$first" -- 'echo changed > /data/home/journey.txt' &&
        hb stop "$first" >/dev/null || return 1
    hb create --name "jr-back-$n" --snapshot "jr-snap-$n" --fail-fast >/dev/null &&
        track "machine:jr-back-$n" || return 1
    want "$(hb exec "jr-back-$n" -- 'cat /data/home/journey.txt')" "$nonce" || return 1
    drop "machine:jr-back-$n" && drop "snap:jr-snap-$n"
}
store_secret() {
    secret=JOURNEY_$n value=secret-$n-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')
    # A secret of the same name would be overwritten.
    there=$(hb secrets ls --json) || return 1
    case "$there" in *"\"$secret\""*) echo "a secret $secret is there already" && return 1 ;; esac
    echo "$value" | hb secrets set "$secret" --host pypi.org >/dev/null && track "secret:$secret"
}
allowlist() {
    m=jr-net-$n
    as_all create --name "$m" --disk-gib 1 --egress allowlist --allow pypi.org \
        --secret "$secret" --fail-fast >/dev/null && track "machine:$m" || return 1
    curl='curl -sS -m 10 -o /dev/null -w %{http_code}:%{size_download}'
    # One project's page: the whole index is 49 MB, more than a slow link brings in 10 s.
    page=https://pypi.org/simple/six/
    want "$(in_guest "$m" "$curl -H \"Authorization: \$$secret\" $page" | cut -d: -f1)" 200 || return 1
    out=$(in_guest "$m" "env; echo \$$secret; $curl $page") || return 1
    case "$out" in *"$value"*) echo "the secret's value is in the guest" && return 1 ;; esac
    # The host's own addresses are the point of this check: without them it proves little.
    hosts=$(ssh "$target" hostname -I) && [ -n "$hosts" ] ||
        { echo "cannot read the host's addresses, so its own port is not tested" && return 1; }
    flat=$(echo "$hosts" | tr '\n' ' ')
    # Every address at once in the guest: a refused one waits out its timeout, and a host has many.
    for proxy in "" "--noproxy '*'"; do
        got=$(in_guest "$m" "for a in example.com 169.254.169.254 $flat; do
            case \$a in *:*) continue ;; esac
            (echo \"\$a \$($curl $proxy http://\$a:$port/ 2>/dev/null)\") &
        done; wait") || return 1
        [ -n "$got" ] || { echo "the guest tested no address" && return 1; }
        bad=$(echo "$got" | grep -v -E ' (000:0|403:0)$')
        [ -z "$bad" ] || { echo "port $port answered ${proxy:-via the proxy}: $bad" && return 1; }
    done
    drop "machine:$m"
}
mcp() {
    m=jr-mcp-$n
    mkfifo "$home/mcp.in"
    HOSTBOX_TOKEN=$own HOSTBOX_HOST=journey hostbox mcp --host journey <"$home/mcp.in" >"$home/mcp.out" 2>&1 &
    server=$!
    exec 3>"$home/mcp.in"
    hello='"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "journey", "version": "1"}'
    call 1 initialize "{$hello}" &&
        printf '{"jsonrpc": "2.0", "method": "notifications/initialized"}\n' >&3 &&
        call 2 tools/list '{}' || return 1
    for tool in create_machine exec delete_machine; do
        grep "\"id\": 2[,}]" "$home/mcp.out" | grep -q "\"$tool\"" || { echo "no tool $tool" && return 1; }
    done
    call 3 tools/call "{\"name\": \"create_machine\", \"arguments\": {\"name\": \"$m\", \"persistentDiskGiB\": 1, \"failFast\": true}}" &&
        track "machine:$m" && call 4 tools/call "{\"name\": \"exec\", \"arguments\": {\"machine\": \"$m\", \"cmd\": \"echo $nonce\"}}" &&
        call 5 tools/call "{\"name\": \"delete_machine\", \"arguments\": {\"machine\": \"$m\", \"confirm\": \"$m\"}}" &&
        gone "machine:$m" || return 1
    grep "\"id\": 4[,}]" "$home/mcp.out" | grep -q "$nonce" || { echo "exec said: $(grep '"id": 4' "$home/mcp.out")" && return 1; }
    exec 3>&-
    wait "$server"
    server=""
    echo "$(grep '"id": 2[,}]' "$home/mcp.out" | grep -o '"inputSchema"' | wc -l | tr -d ' ') tools"
}
call() {
    printf '{"jsonrpc": "2.0", "id": %s, "method": "%s", "params": %s}\n' "$1" "$2" "$3" >&3
    for _ in $(seq 1200); do
        line=$(grep "\"id\": $1[,}]" "$home/mcp.out") && break
        sleep 0.25
    done
    case "${line:-}" in "") echo "no answer to $2 $1" && return 1 ;; *'"isError": true'* | *'"error":'*)
        echo "$line" | cut -c1-300 && return 1 ;; esac
}
delete() {
    for each in $made; do
        case "$each" in token:* | "machine:$keep") continue ;; esac
        drop "$each" || { echo "cannot remove $each" && return 1; }
    done
    left=$(as_all ls) || return 1
    left=$(echo "$left" | grep -e "-$n" || true)
    [ -z "$left" ] || { echo "left: $left" && return 1; }
}
keep_it() {
    hb start "$first" >/dev/null && hb exec "$first" -- 'echo kept by the journey > /data/home/kept'
}

if [ -n "$desktop" ]; then
    step connect connect
    step token tokens
    desktop || { status=1 && exit 1; }
    step delete delete
    exit 0
fi

step connect connect
step token tokens
step create create
step exec run_exec
step file file
step restart restart
step snapshot snapshot
step secret store_secret
step allowlist allowlist
step mcp mcp
[ -z "$keep" ] || step "keep $keep" keep_it
step delete delete
