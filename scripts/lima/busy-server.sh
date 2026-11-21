#!/bin/sh
# Makes a Lima VM look like a rented server with live services, and puts it back.
#   up: ufw on, about 30 neighbours labelled neighbour=1 with published ports and
#     volumes, two accounts with subuids in 165536-296607, a mostly full 1 GiB swap
#     file, and a stopped keeper for each image already there, so a prune leaves it.
#     It refuses, changing nothing, a VM with ufw active, neighbours already, or a
#     Docker that is not on the containerd image store.
#   snapshot: the host's state, normalised so that two boots compare.
#   neighbours: each neighbour runs with its id, restart count, and on this boot its
#     start time, and the proxy and the database answer.
#   down: removes what up made and diffs the host against before up. It removes only
#     the rehearsal of the run id up printed, given as --run ID, or any with --force.
# usage: scripts/lima/busy-server.sh VM up|snapshot|neighbours|down [--run ID] [--force]
set -eu

vm=$1 action=$2 run="" force=0
shift 2
while [ $# -gt 0 ]; do case "$1" in --run) run=$2 && shift ;; --force) force=1 ;; *) exit 2 ;; esac; shift; done
case "$run" in *[!A-Za-z0-9-]*) echo "busy-server: a run id is letters, digits, and -" >&2 && exit 2 ;; esac
[ "$action" != up ] || [ -n "$run" ] || run=$(date +%Y%m%d-%H%M%S)-$$
common() {
    echo "run=$run force=$force action=${action%% *}"
    cat <<'EOF'
set -euo pipefail
st=/var/tmp/busy-server unit=/etc/systemd/system/busy-swap.service
names='{{.Name}} {{.Id}} {{.Config.Image}} {{.RestartCount}} {{.State.Status}}'
# Each chain keeps its rules in order. Docker writes the chains it owns again at each
# boot, in another order, so those are sorted, and in them alone an address of a container
# there now reads as its name. So is each run of the rules it writes per network into raw
# PREROUTING (DROP) and nat POSTROUTING (MASQUERADE), in its place: a run of rules with
# one terminating target means the same in any order. DOCKER-USER is the owner's.
docker_chains='^DOCKER(-FORWARD|-CT|-BRIDGE|-INTERNAL|-ISOLATION-STAGE-[12])?$'
bridge='(docker0|br-[0-9a-f]{12})'
docker_rules="^-A (PREROUTING -d [^ ]+ ! -i $bridge -j DROP|POSTROUTING -s [^ ]+ ! -o $bridge -j MASQUERADE)\$"
rules() {
    map=$(docker ps -q | xargs -r docker inspect -f '{{.Name}}{{range .NetworkSettings.Networks}} {{.IPAddress}}{{end}}')
    sed -E -e '/LIMADNS/d' -e 's/\[[0-9]+:[0-9]+\]//' |
        awk -v f="$1" -v sorted="$docker_chains" -v runs="$docker_rules" -v map="$map" 'BEGIN { OFS = "\t"
                for (i = split(map, m, "\n"); i; i--) for (j = split(m[i], w, " "); j > 1; j--) at[w[j]] = "container" w[1] }
            function named(line,   w, i, a, out) {
                for (i = 1; i <= split(line, w, " "); i++) { a = w[i]; sub(/[\/:].*/, "", a)
                    out = out (i > 1 ? " " : "") (a in at ? at[a] substr(w[i], length(a) + 1) : w[i]) }
                return out }
            /^\*/ { t = substr($0, 2); split("", n) }
            /^:/ { print f " " t, substr($1, 2), 0, "", $0 }
            /^-A / { c = $2; if (c ~ sorted) $0 = named($0)
                k = c ~ sorted ? $0 : $0 ~ runs ? sprintf("%06d~%s", n[c], $0) : sprintf("%06d", ++n[c])
                print f " " t, c, 1, k, $0 }' |
        LC_ALL=C sort -t "$(printf '\t')" -k1,1 -k2,2 -k3,3 -k4,4 | awk -F '\t' '{ print $1, $5 }'
}
snapshot() {
    echo "== iptables, in order but for the chains matching $docker_chains, which name containers, and runs of Docker's rules per network"
    { iptables-save | rules ip4; ip6tables-save | rules ip6; }
    echo "== nft, less the tables iptables-nft keeps"
    nft list tables | { grep -v -E '^table ip6? (filter|nat|raw|mangle|security)$' || true; } | while read -r _ family table; do
        nft list table "$family" "$table" | sed -E -e 's/counter packets [0-9]+ bytes [0-9]+/counter/' -e 's/ # handle [0-9]+//'
    done
    echo "== sysctl"
    # sysctl -a fails on keys it may not read, such as stable_secret.
    { sysctl -a 2>/dev/null || true; } | grep -E '^(vm|net)\.' |
        grep -v -e veth -e nf_conntrack_count -e rss_key -e fastopen_key -e '\.br-' -e '\.hostbox-'
    echo "== swap"
    swapon --show=NAME --noheadings | sort
    for file in /etc/passwd /etc/group /etc/subuid /etc/subgid; do echo "== $file"; cat "$file"; done
    echo "== enabled units"
    systemctl list-unit-files --state=enabled --no-legend | awk '{print $1}' | sort
    echo "== containers"
    docker ps -aq | xargs -r docker inspect -f "$names" | sort
    echo "== images"
    docker images --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}' | sort -u
    echo "== volumes"
    docker volume ls -q | sort
    echo "== networks"
    docker network ls --no-trunc --format '{{.Name}} {{.ID}}' | sed -E 's/^(bridge|host|none) .*/\1/' | sort
    echo "== /etc"
    find /etc -xdev -type f ! -name 'ssh_host_*' -exec sha256sum {} + | sort -k 2
    find /etc -xdev ! -type f -printf '%y %p\n' | sort -k 2
    echo "== /usr/local/bin"
    find /usr/local/bin -printf '%y %p %l\n' | sort -k 2
    echo "== loop devices"
    losetup -n -O NAME,BACK-FILE -l | sort
    echo "== /run/hostbox"
    { find /run/hostbox 2>/dev/null || true; } | sort
    echo "== mounts"
    findmnt -rn -o TARGET,SOURCE,FSTYPE | grep -v -e /run/docker/netns -e /run/user/ -e /run/credentials | sort
}
retag() {
    while read -r tag id; do
        [ "$(docker image inspect -f '{{.Id}}' "$tag" 2>/dev/null)" = "$id" ] && continue
        docker image inspect "$id" >/dev/null 2>&1 && docker tag "$id" "$tag" && echo "retagged $tag"
    done <"$st/tags"
}
# up records what it makes; down asks.
made() { if [ "$action" = up ]; then echo "$1" >>"$st/made"; else grep -qxF "$1" "$st/made" 2>/dev/null; fi; }
neighbours() {
    docker ps -aq --filter label=neighbour=1 | xargs -r docker inspect -f "$names {{.State.StartedAt}}" | sort
}
EOF
}

up() {
    cat <<'EOF'
[ ! -e "$st" ] || { echo "busy-server: up already, as run $(cat "$st/run" 2>/dev/null) ($st is there)" >&2; exit 1; }
for name in panel deploy; do ! id "$name" >/dev/null 2>&1 || { echo "busy-server: $name exists" >&2; exit 1; }; done
ufw status | grep -qx 'Status: inactive' || { echo "busy-server: ufw is active here already, so down could not put it back" >&2; exit 1; }
[ -z "$(docker ps -aq --filter label=neighbour=1)" ] || { echo "busy-server: neighbours are here already" >&2; exit 1; }
[ ! -e /swapfile-busy ] && [ ! -e "$unit" ] && ! systemctl cat busy-swap >/dev/null 2>&1 ||
    { echo "busy-server: /swapfile-busy or a busy-swap unit is here already, and up would overwrite it" >&2; exit 1; }
case "$(docker info --format '{{json .DriverStatus}}')" in *io.containerd.snapshotter.v1*) ;; *)
    echo "busy-server: Docker is not on the containerd image store, and up does not switch it" >&2; exit 1 ;; esac
mkdir "$st" && echo "$run" >"$st/run"
snapshot >"$st/before"
docker images -q --no-trunc | sort -u >"$st/images"
docker images --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}' | { grep -v '<none>' || true; } >"$st/tags"
cp -a /etc/ufw "$st/ufw" && ufw status | head -n 1 >"$st/ufw.status"
mkdir "$st/etc" && cp -p /etc/passwd- /etc/group- /etc/shadow- /etc/gshadow- /etc/subuid- /etc/subgid- "$st/etc"
while read -r id; do docker create --label busy-keep=1 "$id" true >/dev/null; done <"$st/images"

ufw allow 22/tcp >/dev/null && ufw allow 80/tcp >/dev/null && ufw allow 443/tcp >/dev/null
ufw default deny incoming >/dev/null && ufw --force enable
for name in panel:165536-231071 deploy:231072-296607; do
    useradd -M -s /usr/sbin/nologin -K SUB_UID_COUNT=0 -K SUB_GID_COUNT=0 "${name%%:*}"
    made "${name%%:*}"
    usermod --add-subuids "${name#*:}" --add-subgids "${name#*:}" "${name%%:*}"
done

for image in nginx:alpine postgres:16-alpine redis:7-alpine busybox:stable; do docker pull -q "$image"; done
docker images -q --no-trunc | sort -u | comm -13 "$st/images" - >"$st/pulled"
# Each is made only if absent, and recorded, so down removes no one else's.
(set -C && : >/swapfile-busy)
made /swapfile-busy
fallocate -l 1G /swapfile-busy && chmod 600 /swapfile-busy && mkswap -q /swapfile-busy
(set -C && cat >"$unit") <<'UNIT'
[Service]
ExecStartPre=/usr/sbin/swapon /swapfile-busy
ExecStart=/usr/bin/python3 -c "import time; b = bytearray(900 << 20); b[::4096] = b'x' * len(b[::4096]); time.sleep(1e9)"
ExecStopPost=/usr/sbin/swapoff /swapfile-busy
MemoryMax=96M
MemorySwapMax=1G
[Install]
WantedBy=multi-user.target
UNIT
made "$unit"
systemctl daemon-reload && systemctl enable --now busy-swap

run() { docker run -d --restart unless-stopped --label neighbour=1 "$@" >/dev/null; }
page() { echo "mkdir -p /w && echo $1 >/w/index.html && exec httpd -f -p 80 -h /w"; }
docker network create --label neighbour=1 panel >/dev/null
for volume in panel-db panel-cache; do docker volume create --label neighbour=1 "$volume" >/dev/null; done
run --name panel-web --network panel busybox:stable sh -c "$(page neighbour-ok)"
run --name panel-proxy --network panel -p 80:80 -p 443:443 nginx:alpine sh -c \
    'printf "server { listen 80; listen 443; location / { proxy_pass http://panel-web; } }\n" \
    >/etc/nginx/conf.d/default.conf && exec nginx -g "daemon off;"'
run --name panel-api --network panel -p 8000:80 busybox:stable sh -c "$(page api-ok)"
run --name panel-admin --network panel -p 8080:80 busybox:stable sh -c "$(page admin-ok)"
for i in 1 2; do run --name "realtime-$i" -p "600$i:80" busybox:stable sh -c "$(page realtime-ok)"; done
docker network create --label neighbour=1 --subnet 169.254.169.0/24 metadata >/dev/null
run --name metadata --network metadata --ip 169.254.169.254 busybox:stable sh -c "$(page metadata-ok)"
run --name panel-db --network panel -e POSTGRES_PASSWORD=neighbour -v panel-db:/var/lib/postgresql/data postgres:16-alpine
run --name panel-cache --network panel -v panel-cache:/data redis:7-alpine
for i in $(seq 21); do
    run --name "app-$(od -An -N7 -tx1 /dev/urandom | tr -d ' \n')-$i" busybox:stable sleep 2147483647
done
for _ in $(seq 60); do docker exec panel-db pg_isready -q -U postgres 2>/dev/null && break; sleep 1; done; sleep 3
docker exec panel-db psql -q -U postgres -c "create table busy (v text); insert into busy values ('neighbour-ok')"
for _ in $(seq 120); do [ "$(awk '/SwapFree/ { print $2 }' /proc/meminfo)" -lt 262144 ] && break; sleep 1; done
neighbours >"$st/neighbours" && cat /proc/sys/kernel/random/boot_id >"$st/boot"
echo "up: run $run, $(wc -l <"$st/neighbours") neighbours, ufw $(ufw status | head -n 1), swap $(free -m | awk '/Swap/ { print $3 "/" $2 }') MiB used"
EOF
}

check() {
    cat <<'EOF'
neighbours >"$st/now" && said=0
cut -d' ' -f1-5 "$st/neighbours" >"$st/want" && cut -d' ' -f1-5 "$st/now" >"$st/got"
diff "$st/want" "$st/got" || { echo "busy-server: a neighbour changed id, restart count, or state" && said=1; }
if [ "$(cat /proc/sys/kernel/random/boot_id)" = "$(cat "$st/boot")" ]; then
    diff "$st/neighbours" "$st/now" || { echo "busy-server: a neighbour started again on this boot" && said=1; }
else
    echo "rebooted: start times taken again" && cat /proc/sys/kernel/random/boot_id >"$st/boot"
fi
[ "$said" = 1 ] || cp "$st/now" "$st/neighbours"
curl -sf -m 5 http://127.0.0.1/ | grep -q neighbour-ok || { echo "busy-server: the proxy does not answer" && said=1; }
[ "$(docker exec panel-db psql -tA -U postgres -c 'select v from busy')" = neighbour-ok ] ||
    { echo "busy-server: the database lost its row" && said=1; }
echo "neighbours: $(grep -c ' running' "$st/got") of $(wc -l <"$st/want") running$([ "$said" = 0 ] && echo ', unchanged')"
exit "$said"
EOF
}

down() {
    cat <<'EOF'
[ -e "$st" ] || { echo "busy-server: nothing to remove ($st is not there)"; exit 0; }
[ "$force" = 1 ] || [ "$(cat "$st/run" 2>/dev/null)" = "$run" ] || {
    echo "busy-server: this rehearsal is run $(cat "$st/run" 2>/dev/null), not ${run:-yours}; down --run ID, or --force" >&2
    exit 1
}
docker ps -aq --filter label=neighbour=1 | xargs -r docker rm -f >/dev/null
docker ps -aq --filter label=busy-keep=1 | xargs -r docker rm >/dev/null
docker volume ls -q --filter label=neighbour=1 | xargs -r docker volume rm >/dev/null
docker network ls -q --filter label=neighbour=1 | xargs -r docker network rm >/dev/null
xargs -r docker image rm <"$st/pulled" >/dev/null 2>&1 || true
retag
! made "$unit" || { systemctl disable --now busy-swap >/dev/null 2>&1 || true; rm -f "$unit"; systemctl daemon-reload; }
! made /swapfile-busy || { swapoff /swapfile-busy 2>/dev/null || true; rm -f /swapfile-busy; }
for name in panel deploy; do ! made "$name" || userdel "$name" || true; done
cp -p "$st"/etc/* /etc/
ufw --force disable >/dev/null
rm -rf /etc/ufw && cp -a "$st/ufw" /etc/ufw
# Disabling ufw keeps its chains, the jumps to them, and the raw tables it made.
for tables in iptables ip6tables; do
    $tables -S | { grep -- '-j ufw' || true; } | sed 's/^-A/-D/' | while read -r rule; do eval "$tables $rule"; done
    $tables -S | sed -n 's/^-N \(ufw[0-9a-z-]*\)$/\1/p' | xargs -rn1 $tables -X
done
for family in ip:ip4 ip6:ip6; do
    f=${family#*:} family=${family%:*}
    grep -q "^$f raw " "$st/before" || nft delete table "$family" raw 2>/dev/null || true
    for chain in INPUT OUTPUT; do
        grep -q "^$f filter :$chain " "$st/before" && continue
        [ "$(nft list chain "$family" filter "$chain" | grep -cv -e '[{}]' -e 'type filter hook')" != 0 ] ||
            nft delete chain "$family" filter "$chain"
    done
done
# Enabling ufw loads its sysctl.conf, and disabling it sets nothing back.
sed -n '/^== sysctl/,/^== \//p' "$st/before" | grep ' = ' | while IFS= read -r line; do
    [ "$(sysctl -n "${line%% = *}" 2>/dev/null)" = "${line#* = }" ] && continue
    echo "down: setting ${line%% = *} back to ${line#* = }" && sysctl -qw "${line%% = *}=${line#* = }" || true
done
! grep -qx 'Status: active' "$st/ufw.status" || ufw --force enable
# Disabling ufw sets FORWARD to ACCEPT, where Docker may have set DROP.
for family in ip4:iptables ip6:ip6tables; do
    policy=$(sed -n "s/^${family%:*} filter :FORWARD \([A-Z]*\) *$/\1/p" "$st/before")
    [ -z "$policy" ] || ${family#*:} -P FORWARD "$policy"
done
snapshot >"$st/after"
if diff "$st/before" "$st/after"; then echo "down: the host is as it was before up"; rm -rf "$st"; else
    echo "down: the lines above differ from before up; $st is kept"; exit 1; fi
EOF
}

case "$action" in
up | down) ;;
neighbours) action=check ;;
snapshot) action="echo $action" ;;
*) echo "say an action: up, snapshot, neighbours, or down" >&2 && exit 2 ;;
esac
{ common && $action; } | limactl shell --workdir / "$vm" sudo bash -s
