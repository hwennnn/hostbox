#!/bin/sh
# Makes the icons that cannot be SVG from app/icon.svg. Needs rsvg-convert and ImageMagick; run it after a change to that file.
set -eu
cd "$(dirname "$0")/../app"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
for size in 16 32 48; do
    rsvg-convert -w "$size" -h "$size" icon.svg -o "$work/$size.png"
done
magick "$work/16.png" "$work/32.png" "$work/48.png" favicon.ico
# An iPhone rounds the corners itself, so this one is square.
sed 's/ rx="7"//' icon.svg | rsvg-convert -w 180 -h 180 -o apple-icon.png
