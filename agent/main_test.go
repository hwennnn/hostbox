package main

import (
	"encoding/binary"
	"errors"
	"os"
	"reflect"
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
