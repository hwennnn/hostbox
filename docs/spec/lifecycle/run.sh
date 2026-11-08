#!/bin/sh
# Re-run every lifecycle check with plain TLC. Needs Java 11 or later and tla2tools.jar 1.7.4.
#   TLA2TOOLS=/path/to/tla2tools.jar ./run.sh /tmp/hostbox-lifecycle-out
set -u
here=$(cd "$(dirname "$0")" && pwd)
out=${1:?usage: run.sh OUT_DIR (a new folder outside the repo)}
jar=${TLA2TOOLS:?set TLA2TOOLS to the path of tla2tools.jar}
java=${JAVA:-java}
mkdir -p "$out"
cd "$here" || exit 1
for c in Lifecycle LifecycleDocker LifecycleChart MutantRecordLater MutantReaperNoCAS MutantKeepImage MutantRunBeforeDrop; do
	"$java" -cp "$jar" tlc2.TLC -metadir "$out/$c" -config "$c.cfg" Lifecycle.tla >"$out/$c.out" 2>&1
	echo "$c exit=$?"
done
echo "Expected: Lifecycle, LifecycleDocker and LifecycleChart exit 0. The four Mutant configs exit non-zero."
echo "LifecycleLarge.cfg has 5,787,288 states. Run it on its own:"
echo "  java -XX:+UseParallelGC -cp \$TLA2TOOLS tlc2.TLC -workers 8 -config LifecycleLarge.cfg Lifecycle.tla"
