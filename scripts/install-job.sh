#!/bin/sh
# The seven steps in docs/spec/hosts.md#proving-within-seconds, for the CI job install.
set -eu

INSTALL_BAR_MS=180000
CONNECT_BAR_MS=5000
now() { date +%s%3N; }
fail() {
    echo "install job: $1" >&2
    exit 1
}

built=$(HOSTBOX_OLD_SNAPSHOT=1 make --no-print-directory release) || fail "the release failed: $built"
tarball=$(echo "$built" | tail -n 1)
installer=out/release/install.sh

start=$(now)
# shellcheck disable=SC2024
sudo sh "$installer" --from "$tarball" --yes >install.log 2>&1 || {
    cat install.log
    fail "the installer failed"
}
install_ms=$(($(now) - start))
tail -n 3 install.log | head -n 1 | grep -q '^hostbox connect ssh://' || fail "no connect line"

sudo systemctl start ssh
[ -f "$HOME/.ssh/id_ed25519" ] || ssh-keygen -q -t ed25519 -N '' -f "$HOME/.ssh/id_ed25519"
cat "$HOME/.ssh/id_ed25519.pub" >>"$HOME/.ssh/authorized_keys"
chmod 600 "$HOME/.ssh/authorized_keys"
ssh-keyscan -H localhost >>"$HOME/.ssh/known_hosts" 2>/dev/null

hostbox=/usr/local/bin/hostbox
client=$(mktemp -d)
nonce=nonce-$$
start=$(now)
HOME=$client "$hostbox" connect "ssh://$(id -un)@localhost" --name ci
machine=$(HOME=$client HOSTBOX_HOST=ci "$hostbox" create --name ci-job --json | jq -r .id)
answer=$(HOME=$client HOSTBOX_HOST=ci "$hostbox" exec "$machine" "echo $nonce")
connect_ms=$(($(now) - start))
[ "$answer" = "$nonce" ] || fail "the nonce did not come back: $answer"
HOME=$client HOSTBOX_HOST=ci "$hostbox" rm "$machine" --yes

journey=$(HOME=$client HOSTBOX_HOST=ci "$hostbox" token create ci-journey --json | jq -r .token)
HOSTBOX_JOURNEY_ADDRESS=http://127.0.0.1:8817/mcp HOSTBOX_JOURNEY_TOKEN=$journey \
    uv run pytest -q -s -m install tests/journey || fail "the first run over MCP failed"

mark=$(mktemp)
sleep 1
# shellcheck disable=SC2024
sudo sh "$installer" --from "$tarball" >rerun.log 2>&1 || {
    cat rerun.log
    fail "the rerun failed"
}
written=$(sudo find /etc/hostbox /etc/systemd/system/hostboxd.service /etc/systemd/system/hostbox.slice \
    /etc/sysctl.d/90-hostbox.conf /opt/hostbox /var/lib/hostbox/templates /etc/subuid /etc/subgid -newer "$mark")
[ -z "$written" ] || fail "the rerun wrote: $written"

for file in /etc/subuid /etc/subgid; do
    [ "$(grep -c '^hostbox:200000:10000000$' "$file")" = 1 ] || fail "$file has no one row for the guests"
done

install_id=$(sudo cat /etc/hostbox/install_id)
sudo "$hostbox" host uninstall
sudo test -f /var/lib/hostbox/hostbox.sqlite3 || fail "uninstall lost the database"
sudo test -f /etc/hostbox/token || fail "uninstall lost the token"
sudo sh "$installer" --from "$tarball" >/dev/null 2>&1
sudo "$hostbox" host uninstall --purge --confirm "$(hostname)"
for kind in "ps -aq" "volume ls -q" "network ls -q" "image ls -q"; do
    # shellcheck disable=SC2086
    left=$(docker $kind --filter "label=hostbox.install=$install_id")
    [ -z "$left" ] || fail "docker $kind left: $left"
done

{
    echo "| Claim | Measured | Bar |"
    echo "|---|---|---|"
    echo "| install.sh to connect line | $install_ms ms | $INSTALL_BAR_MS ms |"
    echo "| connect to first exec | $connect_ms ms | $CONNECT_BAR_MS ms |"
} | tee install-timings.md >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
[ "$install_ms" -le "$INSTALL_BAR_MS" ] || fail "install took $install_ms ms"
[ "$connect_ms" -le "$CONNECT_BAR_MS" ] || fail "connect took $connect_ms ms"
