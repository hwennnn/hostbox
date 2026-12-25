#!/usr/bin/env bash
# Usage: scripts/bench-limiter.sh <scenario> [bench flags]
# Names the limiter: CPU per process and the host's idle share while a scenario runs,
# and py-spy on hostboxd. A profiler slows the work, so this run's timings are thrown away.
set -u
out=$(mktemp -d)
stdbuf -oL pidstat -u -h 1 >"$out/pidstat" &
stat=$!
stdbuf -oL vmstat 1 >"$out/vmstat" &
vm=$!
HOSTBOX_PORT=0 uv run hostbox bench "$@" --runtime docker >"$out/bench" 2>&1 &
bench=$!
daemon=
while [ -z "$daemon" ] && kill -0 "$bench" 2>/dev/null; do
    daemon=$(pgrep -f -n 'hostbox up --runtime docker')
    sleep 0.1
done
sudo "$(command -v py-spy)" record --format raw --rate 100 --duration "${SECONDS_PROFILED:-20}" \
    --pid "$daemon" --output "$out/stacks" >/dev/null 2>&1
wait "$bench"
kill "$stat" "$vm"
wait 2>/dev/null

echo "== bench (timings thrown away)"
tail -3 "$out/bench"
echo "== CPU seconds a second, by command, top 8 (8 CPUs = 8.00)"
awk '$1 ~ /:/ && NF >= 10 {name = $NF; sub(/[\/-].*/, "", name); cpu[name] += $(NF-2); seen[$1] = 1}
     END {for (c in cpu) printf "%6.2f %s\n", cpu[c] / 100 / length(seen), c}' "$out/pidstat" \
    | sort -rn | head -8
echo "== host CPU share, mean over the run: user, system, idle, wait, stolen"
awk '$1 ~ /^[0-9]+$/ {u += $13; s += $14; i += $15; w += $16; t += $17; n++}
     END {printf "%.0f %.0f %.0f %.0f %.0f\n", u/n, s/n, i/n, w/n, t/n}' "$out/vmstat"
echo "== hostboxd on CPU, by the hostbox frame nearest the top of the stack, top 10"
awk '{n = $NF; sub(/ [0-9]+$/, ""); split($0, f, ";"); name = "not in hostbox"
      for (i = length(f); i > 0; i--) if (f[i] ~ /hostbox\//) {name = f[i]; break}
      count[name] += n; all += n}
     END {for (c in count) printf "%5.1f%% %s\n", 100 * count[c] / all, c; print all " samples" > "/dev/stderr"}' \
    "$out/stacks" | sort -rn | head -10
