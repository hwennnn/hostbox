set -eu
if [ "${1:-}" = verify ]; then
    for suite in trixie trixie-updates trixie-security; do
        case "$suite" in
            trixie) date='Sat, 12 Sep 2026 07:55:41 UTC';;
            trixie-updates) date='Thu, 12 Nov 2026 20:09:40 UTC';;
            trixie-security) date='Thu, 12 Nov 2026 23:08:29 UTC';;
        esac
        for index in /var/lib/apt/lists/snapshot.debian.org_*_dists_${suite}_InRelease; do
            [ "$(sed -n 's/^Date: //p' "$index")" = "$date" ] || {
                echo "Unexpected $suite index: rebuild with the pinned snapshot or update its pin." >&2; exit 1;
            }
        done
    done
    exit
fi
snapshot=20261113T000000Z
rm -f /etc/apt/sources.list.d/debian.sources
options='check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.pgp'
printf '%s\n' \
    "deb [$options] http://snapshot.debian.org/archive/debian/$snapshot trixie main" \
    "deb [$options] http://snapshot.debian.org/archive/debian/$snapshot trixie-updates main" \
    "deb [$options] http://snapshot.debian.org/archive/debian-security/$snapshot trixie-security main" \
    > /etc/apt/sources.list
[ "$0" = /etc/apt/snapshot.sh ] || cp "$0" /etc/apt/snapshot.sh
printf '%s\n' 'APT::Update::Post-Invoke-Success {"sh /etc/apt/snapshot.sh verify";};' > /etc/apt/apt.conf.d/99snapshot
