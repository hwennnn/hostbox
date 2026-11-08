package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"runtime"
	"syscall"
	"time"
	"unsafe"
)

const (
	afVsock      = 40
	blkGetSize64 = 0x80081272
	ext4ResizeFS = 0x40086610
)

func becomeInit() {
	if os.Getpid() != 1 {
		return
	}
	os.Setenv("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
	for _, m := range mountPlan() {
		os.MkdirAll(m.target, 0o755)
		if err := syscall.Mount(m.source, m.target, m.fstype, m.flags, m.data); err != nil {
			fmt.Fprintln(os.Stderr, "hostbox-agent: mount", m.target, err)
		}
	}
	if err := growData(); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: grow /data", err)
	}
	if err := loopbackUp(); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: lo", err)
	}
	for {
		server := exec.Command("/proc/self/exe", serverArgs(os.Args[1:])...)
		server.Stdin, server.Stdout, server.Stderr = os.Stdin, os.Stderr, os.Stderr
		err := server.Start()
		for err == nil {
			var pid int
			pid, err = syscall.Wait4(-1, nil, 0, nil)
			if pid == server.Process.Pid {
				break
			}
		}
		time.Sleep(time.Second)
	}
}

// growData fills a drive that is larger than its filesystem. The guest's kernel does
// it, so the host never parses a filesystem a guest has written.
func growData() error {
	device, err := os.Open("/dev/vdb")
	if err != nil {
		return err
	}
	defer device.Close()
	var size uint64
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, device.Fd(), blkGetSize64, uintptr(unsafe.Pointer(&size))); errno != 0 {
		return errno
	}
	var superblock [4]byte
	if _, err := device.ReadAt(superblock[:], 1028); err != nil {
		return err
	}
	var disk syscall.Statfs_t
	if err := syscall.Statfs("/data", &disk); err != nil {
		return err
	}
	blocks := size / uint64(disk.Bsize)
	if blocks <= uint64(binary.LittleEndian.Uint32(superblock[:])) {
		return nil
	}
	data, err := os.Open("/data")
	if err != nil {
		return err
	}
	defer data.Close()
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, data.Fd(), ext4ResizeFS, uintptr(unsafe.Pointer(&blocks))); errno != 0 {
		return errno
	}
	return nil
}

func loopbackUp() error {
	socket, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer syscall.Close(socket)
	var ifreq [40]byte
	copy(ifreq[:], "lo")
	binary.NativeEndian.PutUint16(ifreq[16:], syscall.IFF_UP)
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(socket), syscall.SIOCSIFFLAGS, uintptr(unsafe.Pointer(&ifreq)))
	if errno != 0 {
		return errno
	}
	return nil
}

func listenVsock(loopback bool) (func() (io.ReadWriteCloser, error), error) {
	socket, err := syscall.Socket(afVsock, syscall.SOCK_STREAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	sockaddrVM := [16]byte{afVsock, 0, 0, 0, 52, 0, 0, 0, 0xff, 0xff, 0xff, 0xff}
	pointer := uintptr(unsafe.Pointer(&sockaddrVM))
	if _, _, errno := syscall.Syscall(syscall.SYS_BIND, uintptr(socket), pointer, 16); errno != 0 {
		return nil, errno
	}
	flags := uintptr(syscall.SOCK_CLOEXEC | syscall.SOCK_NONBLOCK)
	return func() (io.ReadWriteCloser, error) {
		var peer [16]byte
		size := uint32(len(peer))
		conn, _, errno := syscall.Syscall6(syscall.SYS_ACCEPT4, uintptr(socket),
			uintptr(unsafe.Pointer(&peer)), uintptr(unsafe.Pointer(&size)), flags, 0, 0)
		if errno != 0 {
			return nil, errno
		}
		file := os.NewFile(conn, "vsock")
		if !mayConnect(binary.NativeEndian.Uint32(peer[8:12]), loopback) {
			file.Close()
			return nil, errors.New("peer is not the host")
		}
		return file, nil
	}, syscall.Listen(socket, syscall.SOMAXCONN)
}

func dialAs(network, address string, uid uint32) (conn net.Conn, err error) {
	id, done := uintptr(uid), make(chan struct{})
	go func() {
		defer close(done)
		runtime.LockOSThread()
		for _, call := range [][4]uintptr{{syscall.SYS_SETGROUPS}, {syscall.SYS_SETRESGID, id, id, id}, {syscall.SYS_SETRESUID, id, id, id}} {
			if _, _, errno := syscall.RawSyscall(call[0], call[1], call[2], call[3]); errno != 0 && os.Getuid() == 0 {
				err = errno
				return
			}
		}
		conn, err = net.Dial(network, address)
	}()
	<-done
	return conn, err
}
