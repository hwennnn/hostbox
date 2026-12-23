#!/bin/sh
# Builds the site for GitHub Pages and shows what it would put on the gh-pages branch.
# It changes nothing on GitHub unless it is given --push: then the site is public.
set -eu

push=no
case "${1:-}" in
    "") ;;
    --push) push=yes ;;
    *)
        echo "usage: scripts/publish.sh [--push]" >&2
        exit 2
        ;;
esac

cd "$(dirname "$0")/.."
remote=${DOCS_REMOTE:-origin}
export DOCS_BASE_PATH=/hostbox NEXT_TELEMETRY_DISABLED=1
commit=$(git rev-parse HEAD)
changed=$(git status --porcelain -- . ../docs ../README.md ../SETUP.md)

npm ci --no-audit --no-fund
npm run build
touch out/.nojekyll # or GitHub Pages leaves out _next/

echo
echo "== What a public page should not say"
node scripts/scan.mjs

# The commit is made beside the checkout, in an index of its own, so no file or branch here changes.
index=$(mktemp -d)
trap 'rm -rf "$index"' EXIT
git_dir=$(git rev-parse --absolute-git-dir)
site_git() (cd out && GIT_INDEX_FILE="$index/index" git --git-dir="$git_dir" --work-tree=. "$@")
site_git add --all --force .
tree=$(site_git write-tree)
count=$(git ls-tree -r --full-tree --name-only "$tree" | wc -l | tr -d ' ')
if [ "$count" -ne "$(find out -type f | wc -l)" ]; then
    echo "publish: the commit holds $count files, and out/ holds another number" >&2
    exit 1
fi

parent=
if [ -n "$(git ls-remote --heads "$remote" gh-pages)" ]; then
    git fetch --quiet "$remote" gh-pages
    parent=$(git rev-parse FETCH_HEAD)
fi

echo
echo "== What gh-pages would hold, from commit $commit"
echo "$count files, $(du -sh out | cut -f1), pages:"
git ls-tree -r --full-tree --name-only "$tree" | sed -n 's|^\(.*\)index\.html$|  /hostbox/\1|p'
if [ -n "$parent" ]; then
    echo "Against what is there now: $(git diff --shortstat "$parent" "$tree")"
else
    echo "There is no gh-pages branch on $remote yet."
fi

if [ "$push" = no ]; then
    echo
    echo "Nothing was pushed. scripts/publish.sh --push makes this public."
    exit 0
fi
if [ -n "$changed" ]; then
    echo "publish: refused, since these are not committed:" >&2
    echo "$changed" >&2
    exit 1
fi
new=$(git commit-tree "$tree" ${parent:+-p "$parent"} -m "Site of $commit")
git push "$remote" "$new:refs/heads/gh-pages"
echo "Pushed $new to gh-pages on $remote."
