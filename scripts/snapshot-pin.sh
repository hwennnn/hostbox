#!/bin/sh
# The Debian snapshot pin in templates/base/snapshot.sh.
# day: prints its day as YYYY-MM-DD, which a release records in its manifest.json.
# check: prints its age in days, or exits 1 once it is older than max_days.
# bump [YYYYMMDD]: moves it to that day's snapshot, by default the newest one that can no
# longer change, with the Date of each suite's signed index there, which every apt update
# compares. The archive imports some runs hours late, under the times they were made, so
# a snapshot from less than settle_hours ago can still change its indices.
set -eu

max_days=14
settle_hours=48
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
    if [ "$day" -gt "$(date -u +%Y%m%d)" ]; then
        echo "the Debian snapshot pin, $day, is after today, so no such snapshot exists" >&2
        exit 1
    fi
    days=$(( ($(date -u +%s) - $(epoch "$day")) / 86400 ))
    if [ "$days" -gt "$max_days" ]; then
        echo "the Debian snapshot pin, $day, is $days days old, past $max_days, so base would" \
            "lack every Debian security fix since: run scripts/snapshot-pin.sh bump, then commit it" >&2
        exit 1
    fi
    echo "$days"
    ;;
bump)
    now=$(date -u +%s)
    settled=$((now - settle_hours * 3600))
    day=${2:-$(date -u -d "@$settled" +%Y%m%d 2>/dev/null || date -u -r "$settled" +%Y%m%d)}
    case "$day" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;; *) usage ;; esac
    at=$(epoch "$day") || usage
    if [ "$at" -gt "$settled" ]; then
        echo "$day's snapshot began less than $settle_hours hours ago, so the archive can" \
            "still import runs from before it that change its indices: name an older day" >&2
        exit 2
    elif [ $(( (now - at) / 86400 )) -gt "$max_days" ]; then
        echo "$day is more than $max_days days old, which scripts/release.sh refuses" >&2
        exit 2
    elif [ "$day" -lt "$(pinned)" ] && [ "$(epoch "$(pinned)")" -le "$settled" ]; then
        echo "$day is before the pin, $(pinned), whose snapshot can no longer change" >&2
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
