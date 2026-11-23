#!/bin/sh
# The Debian snapshot pin in templates/base/snapshot.sh.
# day: prints its day as YYYY-MM-DD, which a release records in its manifest.json.
# check: prints its age in days, or exits 1 once it is older than max_days.
# bump [YYYYMMDD]: moves it to that day's snapshot, today's by default, with the
# Date of each suite's signed index there, which every apt update compares.
set -eu

max_days=14
pin=$(dirname "$0")/../templates/base/snapshot.sh

usage() {
    echo "usage: $0 day | check | bump [YYYYMMDD]" >&2
    exit 2
}
epoch() { date -u -d "$1" +%s 2>/dev/null || date -u -j -f %Y%m%d%H%M%S "${1}000000" +%s; }
pinned() { sed -n 's/^snapshot=\([0-9]\{8\}\)T000000Z$/\1/p' "$pin"; }

case "${1:-}" in
day)
    pinned | sed -n 's/^\([0-9]\{4\}\)\([0-9]\{2\}\)\([0-9]\{2\}\)$/\1-\2-\3/p' | grep . || exit 2
    ;;
check)
    day=$(pinned)
    [ -n "$day" ] || { echo "$pin names no snapshot=YYYYMMDDT000000Z" >&2; exit 2; }
    days=$(( ($(date -u +%s) - $(epoch "$day")) / 86400 ))
    if [ "$days" -gt "$max_days" ]; then
        echo "the Debian snapshot pin, $day, is $days days old, past $max_days, so base would" \
            "lack every Debian security fix since: run scripts/snapshot-pin.sh bump" >&2
        exit 1
    fi
    echo "$days"
    ;;
bump)
    day=${2:-$(date -u +%Y%m%d)}
    case "$day" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;; *) usage ;; esac
    if [ "$day" -lt "$(pinned)" ] || [ "$day" -gt "$(date -u +%Y%m%d)" ]; then
        echo "$day is before the pin, $(pinned), or after today" >&2
        exit 2
    fi
    script=$(sed "s/^snapshot=.*/snapshot=${day}T000000Z/" "$pin")
    for suite in trixie trixie-updates trixie-security; do
        archive=debian
        [ "$suite" != trixie-security ] || archive=debian-security
        url=https://snapshot.debian.org/archive/$archive/${day}T000000Z/dists/$suite/InRelease
        date=$(curl -fsSL --retry 3 "$url" | sed -n 's/^Date: //p')
        case "$date" in
        *[!A-Za-z0-9,:\ ]* | '') echo "no Date in $url" >&2; exit 1 ;;
        esac
        script=$(printf '%s\n' "$script" | sed "s/^\( *$suite) date='\)[^']*';;$/\1$date';;/")
    done
    printf '%s\n' "$script" > "$pin"
    echo "The pin is ${day}T000000Z. base's bytes change, so on a Linux host with Docker:"
    echo "  hostbox template build base, then dev, desktop, and agent, which rebuild on it"
    echo "  make kernel, whose build packages come from the pin"
    echo "  make test-docker and make test-kvm, then commit; the next release carries the new base"
    ;;
*) usage ;;
esac
