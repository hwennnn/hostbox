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
