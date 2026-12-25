package main

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"reflect"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestMountPlanHasTheGuestMounts(t *testing.T) {
	want := []mount{{"proc", "/proc", "proc", 0, ""}, {"sys", "/sys", "sysfs", 0, ""}, {"dev", "/dev", "devtmpfs", 0, ""},
		{"shm", "/dev/shm", "tmpfs", 0, ""}, {"tmp", "/tmp", "tmpfs", 0, ""},
		{"run", "/run", "tmpfs", 14, "size=16m,uid=1001,gid=1001,mode=0755"},
		{"desktop", "/run/hostbox-desktop", "tmpfs", 14, "size=1m,nr_inodes=64,uid=1002,gid=1002,mode=0700"},
		{"/dev/vdb", "/data", "ext4", 6, ""}}
	if got := mountPlan(); !reflect.DeepEqual(got, want) {
		t.Fatalf("mountPlan() = %v", got)
	}
}

func TestTheGuestKernelCompactsWhatItFreesIntoBlocksItCanReport(t *testing.T) {
	proc := t.TempDir()
	os.MkdirAll(proc+"/sys/vm", 0o755)
	os.WriteFile(proc+"/sys/vm/compaction_proactiveness", []byte("20\n"), 0o644)
	if err := compactFreely(proc); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(proc + "/sys/vm/compaction_proactiveness"); string(got) != "100" {
		t.Fatalf("compaction_proactiveness = %q", got)
	}
	if compactFreely(t.TempDir()) == nil {
		t.Fatal("a kernel without the setting went unsaid")
	}
}

func TestOnlyTheHostMayConnect(t *testing.T) {
	for _, c := range []struct {
		cid      uint32
		loopback bool
		want     bool
	}{{2, false, true}, {1, false, false}, {3, false, false}, {0, false, false}, {1, true, true}, {3, true, false}} {
		if got := mayConnect(c.cid, c.loopback); got != c.want {
			t.Errorf("mayConnect(%d, %v) = %v", c.cid, c.loopback, got)
		}
	}
}

func TestOnlyTheLoopbackFlagReachesTheServer(t *testing.T) {
	if got := serverArgs([]string{"nomodule", "/tmp/a"}); len(got) != 0 {
		t.Fatalf("serverArgs passed boot parameters on: %v", got)
	}
	if got := serverArgs([]string{"nomodule", loopbackFlag}); !reflect.DeepEqual(got, []string{loopbackFlag}) {
		t.Fatalf("serverArgs dropped the flag: %v", got)
	}
}

func TestTheLeaseExpiresAfterSixtyChecksWithNoRenewal(t *testing.T) {
	checks := leaseChecks([]string{"nomodule", "/tmp/a"})
	watch := leaseWatch{checks: checks}
	booted, renewed := time.Unix(100, 0), time.Unix(400, 0)
	for check := 1; check < checks; check++ {
		if watch.expired(booted) {
			t.Fatalf("expired at check %d", check)
		}
	}
	if watch.expired(renewed) {
		t.Fatal("a renewed lease expired")
	}
	for check := 1; check < checks; check++ {
		if watch.expired(renewed) {
			t.Fatalf("expired %d checks after a renewal", check)
		}
	}
	if checks != 60 || !watch.expired(renewed) {
		t.Fatalf("still alive after %d checks with no renewal", checks)
	}
}

func TestAMissingLeaseExpires(t *testing.T) {
	watch := leaseWatch{checks: 60}
	for check := 1; check < 60; check++ {
		watch.expired(time.Time{})
	}
	if !watch.expired(time.Time{}) {
		t.Fatal("a guest with no lease file is kept alive")
	}
}

func TestOnlyTheFlagShortensTheLease(t *testing.T) {
	if got := leaseChecks([]string{"nomodule", shortLeaseFlag}); got != 6 {
		t.Fatalf("the flag gave %d checks", got)
	}
	if got := leaseChecks([]string{"nomodule", shortLeaseFlag + "=1", "-test-short-lease"}); got != 60 {
		t.Fatalf("a near miss gave %d checks", got)
	}
}

func TestOnlyEightBytesAfterTheEpochSetTheClock(t *testing.T) {
	now := time.Date(2026, 11, 14, 20, 30, 0, 123456789, time.UTC)
	got, ok := clockValue(binary.BigEndian.AppendUint64(nil, uint64(now.UnixNano())))
	if !ok || !time.Unix(got.Unix()).Equal(now.Round(time.Microsecond)) {
		t.Fatalf("clockValue = %v, %v", got, ok)
	}
	for _, payload := range [][]byte{nil, make([]byte, 7), make([]byte, 9), make([]byte, 8), {0xff, 0, 0, 0, 0, 0, 0, 0}} {
		if _, ok := clockValue(payload); ok {
			t.Errorf("clockValue(%x) was accepted", payload)
		}
	}
}

func TestARenewalAfterTheClockJumpsEitherWayKeepsTheLease(t *testing.T) {
	watch, renewed := leaseWatch{checks: 2}, time.Unix(1_800_000_000, 0)
	for _, jump := range []time.Duration{0, 12 * time.Hour, -12 * time.Hour} {
		renewed = renewed.Add(jump + time.Second)
		if watch.expired(renewed) || watch.expired(renewed) {
			t.Fatalf("the lease expired one check after a renewal %v away", jump)
		}
	}
	if !watch.expired(renewed) {
		t.Fatal("the lease outlived its checks")
	}
}

type pool struct {
	calls           []string
	added           []byte
	addErr, seedErr error
}

func (p *pool) addEntropy(info []byte) error {
	p.calls, p.added = append(p.calls, "add"), info
	return p.addErr
}

func (p *pool) reseed() error {
	p.calls = append(p.calls, "reseed")
	return p.seedErr
}

func TestTheSeedIsCreditedInFullAndThenTheKernelReseeds(t *testing.T) {
	seed := make([]byte, seedBytes)
	for i := range seed {
		seed[i] = byte(i + 1)
	}
	kernel := &pool{}
	if got := reseedWith(kernel, seed); got != nil || !reflect.DeepEqual(kernel.calls, []string{"add", "reseed"}) {
		t.Fatalf("reseedWith = %v after %v", got, kernel.calls)
	}
	bits, size := binary.NativeEndian.Uint32(kernel.added), binary.NativeEndian.Uint32(kernel.added[4:])
	if bits != 512 || size != 64 || !reflect.DeepEqual(kernel.added[8:], seed) {
		t.Fatalf("rand_pool_info = %d bits, %d bytes, %x", bits, size, kernel.added[8:])
	}
}

func TestARefusalAnswersItsErrnoAndStopsThere(t *testing.T) {
	for want, kernel := range map[syscall.Errno]*pool{syscall.EPERM: {addErr: &os.PathError{Err: syscall.EPERM}},
		syscall.EINVAL: {seedErr: syscall.EINVAL}, syscall.ENOSYS: {seedErr: errors.ErrUnsupported}} {
		got, calls := reseedWith(kernel, make([]byte, seedBytes)), map[bool]int{true: 1, false: 2}[want == syscall.EPERM]
		if !reflect.DeepEqual(got, []byte{byte(want)}) || len(kernel.calls) != calls {
			t.Errorf("answered %v after %v, want %v", got, kernel.calls, want)
		}
	}
}

func TestTheImagesEnvIsReadWholeOrNotAtAllAndNeverBlocks(t *testing.T) {
	folder := t.TempDir()
	write := func(content string) string {
		path := folder + "/env.json"
		os.WriteFile(path, []byte(content), 0o644)
		return path
	}
	for _, c := range []struct {
		content string
		want    []string
	}{
		{`["FOO=bar","BAZ=a b=c","LINES=one\ntwo","Q=\"'"]`, []string{"FOO=bar", "BAZ=a b=c", "LINES=one\ntwo", "Q=\"'"}},
		{`[]`, nil},
		{`null`, nil},
		{`["FOO=bar","=nameless","NOEQUALS","EMPTY="]`, []string{"FOO=bar", "EMPTY="}},
		{`{"FOO":"bar"}`, nil},
		{`["FOO=bar"`, nil},
		{"[\"FOO=a\x00b\"]", nil},
		{`["FOO=a\u0000b","OK=1"]`, []string{"OK=1"}},
	} {
		if got := imageEnv(write(c.content)); !reflect.DeepEqual(got, c.want) {
			t.Errorf("imageEnv(%q) = %q, want %q", c.content, got, c.want)
		}
	}
	syscall.Mkfifo(folder+"/fifo", 0o644)
	os.Mkdir(folder+"/folder", 0o755)
	os.Symlink(write(`["FOO=bar"]`), folder+"/link")
	os.WriteFile(folder+"/huge", []byte(`["A=`+strings.Repeat("x", imageEnvMost)+`"]`), 0o644)
	console, _ := os.CreateTemp(folder, "console")
	defer func(stderr *os.File) { os.Stderr = stderr }(os.Stderr)
	os.Stderr = console
	for _, path := range []string{folder + "/missing", folder + "/fifo", "/dev/null", folder + "/folder", folder + "/link", folder + "/huge"} {
		read := make(chan []string)
		go func() { read <- imageEnv(path) }()
		select {
		case got := <-read:
			if got != nil {
				t.Errorf("imageEnv(%s) = %q", path, got)
			}
		case <-time.After(2 * time.Second):
			t.Fatalf("imageEnv(%s) blocked", path)
		}
	}
	said, _ := os.ReadFile(console.Name())
	if lines := strings.Count(string(said), "hostbox-agent: the image's env is ignored:"); lines != 5 {
		t.Errorf("the console said %d lines, not 5:\n%s", lines, said)
	}
}

func TestOnlyABareNameOnAnotherPathStartsThroughBash(t *testing.T) {
	own := "PATH=" + os.Getenv("PATH")
	for _, c := range []struct {
		name string
		env  []string
		want bool
	}{
		{"tool", []string{own}, false},
		{"tool", []string{own, "FOO=bar"}, false},
		{"tool", []string{own, "PATH=/opt/tools:" + os.Getenv("PATH")}, true},
		{"tool", []string{own, "PATH="}, true},
		{"tool", []string{"PATH=/opt/tools", own}, false},
		{"./tool", []string{own, "PATH=/opt/tools"}, false},
		{"bash", []string{own, "PATH=/opt/tools"}, false}, // as Docker's side: bash is its own shell
		{"/opt/tools/tool", []string{own, "PATH=/opt/tools"}, false},
	} {
		if got := wrapped(c.name, c.env); got != c.want {
			t.Errorf("wrapped(%q, %q) = %v", c.name, c.env, got)
		}
	}
}

func TestACommandGetsThePathThenTheImagesEnvThenTheRequests(t *testing.T) {
	path := "PATH=" + os.Getenv("PATH")
	for _, c := range []struct {
		image []string
		req   map[string]string
		want  []string
	}{
		{nil, nil, []string{path}},
		{nil, map[string]string{"A": "1"}, []string{path, "A=1"}},
		{[]string{"PATH=/opt/image:/usr/bin", "FOO=bar"}, nil, []string{"PATH=/opt/image:/usr/bin", "FOO=bar"}},
		{[]string{"FOO=bar", "BAZ=a b=c"}, map[string]string{"FOO": "exec"}, []string{path, "BAZ=a b=c", "FOO=exec"}},
		{[]string{"PATH=/opt/image"}, map[string]string{"PATH": "/mine"}, []string{"PATH=/mine"}},
		{[]string{"HOME=/opt/x"}, map[string]string{"HOME": "/data/home"}, []string{path, "HOME=/data/home"}},
	} {
		cmd := exec.Command("true")
		cmd.Env = commandEnv(c.image, c.req)
		got := cmd.Environ()
		slices.Sort(got)
		slices.Sort(c.want)
		if !reflect.DeepEqual(got, c.want) {
			t.Errorf("commandEnv(%q, %v) = %q, want %q", c.image, c.req, got, c.want)
		}
	}
}

func TestADeclaredPathIsMountedOnlyWhereItHidesNothingTheAgentNeeds(t *testing.T) {
	path := t.TempDir() + "/volumes.json"
	refused := []string{"spill", "/a/../b", "/", "/x/", "/data", "/data/x", "/usr", "/usr/local/bin/hostbox-agent",
		"/etc", "/etc/hostbox", "/etc/hostbox/env.json", "/proc/x", "/dev", "/run/hostbox-desktop", "/tmp", "/sys"}
	var given, want []string
	for n := range 17 {
		given = append(given, fmt.Sprintf("/spill/%02d", n), refused[n%len(refused)])
		want = append(want, fmt.Sprintf("/spill/%02d", n))
	}
	content, _ := json.Marshal(given)
	os.WriteFile(path, content, 0o644)
	console, _ := os.CreateTemp(t.TempDir(), "console")
	defer func(stderr *os.File) { os.Stderr = stderr }(os.Stderr)
	os.Stderr = console
	if got := declaredPaths(path); !reflect.DeepEqual(got, want[:16]) {
		t.Errorf("declaredPaths = %v, want %v", got, want[:16])
	}
	said, _ := os.ReadFile(console.Name())
	for _, target := range append(refused, "/spill/16") {
		if !strings.Contains(string(said), fmt.Sprintf("hostbox-agent: the image's volume %q is not mounted: ", target)) {
			t.Errorf("console said nothing of %q: %s", target, said)
		}
	}
	for _, content := range []string{`{"/spill":{}}`, `["/spill"`} {
		os.WriteFile(path, []byte(content), 0o644)
		if got := declaredPaths(path); got != nil {
			t.Errorf("declaredPaths(%q) = %v", content, got)
		}
	}
	if got := declaredPaths(path + ".missing"); got != nil {
		t.Errorf("declaredPaths(missing) = %v", got)
	}
}

func TestTheDevLinksAreMadeAsAContainerEngineMakesThem(t *testing.T) {
	dev := t.TempDir()
	os.WriteFile(dev+"/stdout", []byte("kept"), 0o644)
	for range 2 {
		if err := makeDevLinks(dev); err != nil {
			t.Fatal(err)
		}
	}
	want := map[string]string{"fd": "/proc/self/fd", "stdin": "/proc/self/fd/0", "stderr": "/proc/self/fd/2"}
	for name, target := range want {
		if got, err := os.Readlink(dev + "/" + name); got != target {
			t.Errorf("/dev/%s links to %q (%v), want %q", name, got, err, target)
		}
	}
	if kept, _ := os.ReadFile(dev + "/stdout"); string(kept) != "kept" {
		t.Errorf("an entry already there was replaced: %q", kept)
	}
}
