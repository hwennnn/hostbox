package main

import (
	"reflect"
	"testing"
)

func TestMountPlanHasTheGuestMounts(t *testing.T) {
	want := []mount{{"proc", "/proc", "proc", 0, ""}, {"sys", "/sys", "sysfs", 0, ""}, {"dev", "/dev", "devtmpfs", 0, ""},
		{"shm", "/dev/shm", "tmpfs", 0, ""}, {"tmp", "/tmp", "tmpfs", 0, ""},
		{"run", "/run", "tmpfs", 14, "size=16m,uid=1001,gid=1001,mode=0755"},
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
