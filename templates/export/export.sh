#!/bin/sh
set -eu
mkdir /tree
tar -xf - -C /tree
rm -f /tree/.dockerenv
mv -f /tree/etc/hostbox/passwd /tree/etc/hostbox/group /tree/etc/
install -d -o 1000 -g 1000 /tree/data /tree/data/home
install -m 755 /in/agent /tree/usr/local/bin/hostbox-agent
# The image's own time and id, so one image gives one root, byte for byte.
find /tree -newermt "@$4" -exec touch -h -d "@$4" {} +
mib=$(du -sm /tree | cut -f1)
truncate -s "$((mib + mib / 4 + 64))M" "/out/$1"
E2FSPROGS_FAKE_TIME="$4" SOURCE_DATE_EPOCH="$4" mkfs.ext4 -q -F -L "$3" \
    -U "$5" -E hash_seed="$5" -d /tree "/out/$1"
chown "$2" "/out/$1"
