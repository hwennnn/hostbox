package main

import (
	"crypto/rand"
	"os"
	"syscall"
	"testing"
)

func TestTheGuestKernelTakesTheSeedAndReseeds(t *testing.T) {
	if os.Getuid() != 0 {
		t.Skip("crediting entropy needs CAP_SYS_ADMIN: run as root")
	}
	seed := make([]byte, seedBytes)
	rand.Read(seed)
	if got := reseedWith(guestRandom{}, seed); got != nil {
		t.Fatalf("the kernel refused the seed or the reseed: %v", syscall.Errno(got[0]))
	}
}

func TestADeclaredPathIsReachedThroughNoLink(t *testing.T) {
	root := t.TempDir()
	os.MkdirAll(root+"/data/home", 0o755)
	os.MkdirAll(root+"/var/cache", 0o755)
	os.Symlink("data", root+"/spill")
	os.Symlink("/data", root+"/var/spill")
	os.WriteFile(root+"/file", nil, 0o644)
	for _, target := range []string{"/spill", "/spill/home", "/var/spill", "/file", "/file/x"} {
		if folder, err := reach(root, target); err == nil {
			syscall.Close(folder)
			t.Errorf("reach(%q) went through", target)
		}
	}
	for _, target := range []string{"/var/cache", "/var/cache/new/er"} {
		folder, err := reach(root, target)
		if err != nil {
			t.Fatalf("reach(%q): %v", target, err)
		}
		var info, want syscall.Stat_t
		syscall.Fstat(folder, &info)
		syscall.Stat(root+target, &want)
		if syscall.Close(folder); info.Ino != want.Ino {
			t.Errorf("reach(%q) opened another folder", target)
		}
	}
}
