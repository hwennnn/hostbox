#!/bin/sh
set -eu
name=$1 owner=$2 label=$3 when=$4 id=$5 agent=usr/local/bin/hostbox-agent
shift 5
# The first part of a path in the tree that is a symlink, and where it points.
linked() (
    at=/tree IFS=/
    set -f
    for part in $1; do
        at=$at/$part
        if [ -L "$at" ]; then
            echo "/${at#/tree/} is a link to $(readlink "$at") in the image"
            return 0
        fi
    done
    return 1
)
refuse() { echo "refused: $*" >&2; exit 3; }
mkdir /tree
tar -xf - -C /tree
rm -f /tree/.dockerenv
mv -f /tree/etc/hostbox/passwd /tree/etc/hostbox/group /tree/etc/
# The image's Env, a JSON array, which the guest agent gives every command.
rm -f /tree/etc/hostbox/env.json
install -m 644 /in/env.json /tree/etc/hostbox/env.json
# The paths the image declares a volume at, which docker export leaves out: the guest
# agent mounts a tmpfs at each, on the read-only root.
rm -f /tree/etc/hostbox/volumes.json
install -m 644 /in/volumes.json /tree/etc/hostbox/volumes.json
install -d -o 1000 -g 1000 /tree/data /tree/data/home
if said=$(linked $agent); then
    refuse "$said, where the guest agent goes, so this is not a template"
fi
install -m 755 /in/agent /tree/$agent
# Each mount point, after the agent, and only where no link takes it elsewhere.
for path; do
    if said=$(linked "${path#/}"); then
        refuse "it declares VOLUME $path, and $said, which the guest agent would not"\
            "mount through, so this is not a template: declare the folder the link names"
    fi
    mkdir -p -- "/tree$path" 2>/dev/null ||
        refuse "it declares VOLUME $path, and a file in the image is in its way, so this"\
            "is not a template"
done
if [ ! -f /tree/$agent ] || [ ! -x /tree/$agent ] || linked $agent >/dev/null; then
    refuse "/$agent is not the guest agent, so the root would not boot: this is not a"\
        "template"
fi
# The image's own time and id, so one image gives one root, byte for byte.
find /tree -newermt "@$when" -exec touch -h -d "@$when" {} +
mib=$(du -sm /tree | cut -f1)
truncate -s "$((mib + mib / 4 + 64))M" "/out/$name"
E2FSPROGS_FAKE_TIME="$when" SOURCE_DATE_EPOCH="$when" mkfs.ext4 -q -F -L "$label" \
    -U "$id" -E hash_seed="$id" -d /tree "/out/$name"
chown "$owner" "/out/$name"
