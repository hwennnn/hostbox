#!/usr/bin/env bash
# Usage: scripts/bench-compare.sh <base ref> [docker|fake]
# The merge base against this checkout, in alternating rounds. A regression
# runs once more with 20 rounds a side, and only a second failure counts.
set -u

runtime=${2:-docker}
cd "$(dirname "$0")/.." || exit 1
base=$(git merge-base "$1" HEAD) || exit 1
checkout=$(mktemp -d)
trap 'git worktree remove --force "$checkout"' EXIT
git worktree add --quiet --detach "$checkout" "$base" || exit 1
(cd "$checkout" && uv sync --locked --quiet) || exit 1

if [ "$runtime" = docker ] && ! docker image inspect hostbox-template-base:latest >/dev/null 2>&1; then
    uv run hostbox template build base >/dev/null || exit 1
fi

compare() {
    uv run hostbox bench compare --base "$checkout" --runtime "$runtime" \
        --rounds "$1" --samples "${BENCH_SAMPLES:-20}" \
        ${BENCH_TEMPLATE:+--template "$BENCH_TEMPLATE"} \
        --out "${BENCH_OUT:-bench-compare.jsonl}"
}

compare "${BENCH_ROUNDS:-10}"
status=$?
if [ "$status" -eq 1 ]; then
    compare $((2 * ${BENCH_ROUNDS:-10}))
    status=$?
fi
exit "$status"
