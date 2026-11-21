#!/bin/sh
set -eu
mkdir /tree
tar -xf - -C /tree
rm -f /tree/.dockerenv
mv -f /tree/etc/hostbox/passwd /tree/etc/hostbox/group /tree/etc/
install -d -o 1000 -g 1000 /tree/data /tree/data/home
install -m 755 /in/agent /tree/usr/local/bin/hostbox-agent
mib=$(du -sm /tree | cut -f1)
truncate -s "$((mib + mib / 4 + 64))M" "/out/$1"
mkfs.ext4 -q -F -L "$3" -d /tree "/out/$1"
chown "$2" "/out/$1"
