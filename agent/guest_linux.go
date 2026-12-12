package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

const (
	afVsock      = 40
	blkGetSize64 = 0x80081272
	ext4ResizeFS = 0x40086610
	// RNDADDENTROPY is _IOW('R', 0x03, int[2]) and RNDRESEEDCRNG _IO('R', 0x07), the
	// same on amd64 and arm64.
	rndAddEntropy = 0x40085203
	rndReseedCRNG = 0x5207
	oPath         = 0x200000 // O_PATH, the same on amd64 and arm64
)

type guestRandom struct{}

func (guestRandom) addEntropy(info []byte) error { return urandomIoctl(rndAddEntropy, info) }

func (guestRandom) reseed() error { return urandomIoctl(rndReseedCRNG, nil) }

func urandomIoctl(request uintptr, argument []byte) error {
	device, err := os.Open("/dev/urandom")
	if err != nil {
		return err
	}
	defer device.Close()
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, device.Fd(), request, uintptr(unsafe.Pointer(unsafe.SliceData(argument))))
	runtime.KeepAlive(argument)
	if errno != 0 {
		return errno
	}
	return nil
}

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
	if err := compactFreely("/proc"); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: compaction", err)
	}
	if err := makeDevLinks("/dev"); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: /dev links", err)
	}
	for _, target := range declaredPaths(imageVolumesPath) {
		if err := mountDeclared("/", target); err != nil {
			fmt.Fprintln(os.Stderr, "hostbox-agent: the image's volume", target, "is not mounted:", err)
		}
	}
	if err := makeLease(); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: no dead-man lease:", err)
	} else {
		go keepLease()
	}
	if err := growData(); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: grow /data", err)
	}
	if err := shareData(); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: /data", err)
	}
	if err := loopbackUp(); err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: lo", err)
	}
	held, err := vsockListener()
	if err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: listen", err)
	}
	for {
		server := exec.Command("/proc/self/exe", serverArgs(os.Args[1:])...)
		server.Stdin, server.Stdout, server.Stderr = os.Stdin, os.Stderr, os.Stderr
		if held != nil {
			server.ExtraFiles = []*os.File{held}
		}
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

// mountDeclared mounts a declared path's tmpfs onto the folder reach opened, so no link
// in the root takes it onto /data or anything else.
func mountDeclared(root, target string) error {
	folder, err := reach(root, target)
	if err != nil {
		return err
	}
	defer syscall.Close(folder)
	at := fmt.Sprintf("/proc/self/fd/%d", folder)
	return syscall.Mount("tmpfs", at, "tmpfs", msNosuid|msNodev|msNoexec, spill)
}

// reach opens the folder at target under root one part at a time, through no symlink,
// and makes a part that is missing, which only a tmpfs mounted before can hold.
func reach(root, target string) (int, error) {
	folder, err := syscall.Open(root, oPath|syscall.O_DIRECTORY|syscall.O_CLOEXEC, 0)
	for _, part := range strings.Split(target[1:], "/") {
		if err != nil {
			return -1, err
		}
		folder, err = step(folder, part)
	}
	return folder, err
}

// step opens the folder part in folder, which it closes.
func step(folder int, part string) (int, error) {
	defer syscall.Close(folder)
	const flags = oPath | syscall.O_NOFOLLOW | syscall.O_CLOEXEC
	next, err := syscall.Openat(folder, part, flags, 0)
	if err == syscall.ENOENT && syscall.Mkdirat(folder, part, 0o755) == nil {
		next, err = syscall.Openat(folder, part, flags, 0)
	}
	if err != nil {
		return -1, err
	}
	var info syscall.Stat_t
	if err = syscall.Fstat(next, &info); err == nil && info.Mode&syscall.S_IFMT != syscall.S_IFDIR {
		err = fmt.Errorf("%s is a link, which is not followed, or a file", part)
	}
	if err != nil {
		syscall.Close(next)
		return -1, err
	}
	return next, nil
}

// makeLease gives the lease and its folder to init, as hostbox-init makes them in a
// container, so only an exec as init renews it.
func makeLease() error {
	owner := int(users["init"])
	if err := os.Mkdir(filepath.Dir(leasePath), 0o755); err != nil {
		return err
	}
	if err := os.Chown(filepath.Dir(leasePath), owner, owner); err != nil {
		return err
	}
	lease, err := os.OpenFile(leasePath, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o644)
	if err != nil {
		return err
	}
	defer lease.Close()
	return lease.Chown(owner, owner)
}

// keepLease ends the guest once the lease has gone unrenewed for the watch's checks.
// A reboot is how a Firecracker guest ends: its VMM exits.
func keepLease() {
	watch := leaseWatch{checks: leaseChecks(os.Args[1:])}
	for {
		time.Sleep(leaseEvery)
		var changed time.Time
		if info, err := os.Lstat(leasePath); err == nil {
			changed = info.ModTime()
		}
		if watch.expired(changed) {
			fmt.Fprintln(os.Stderr, "hostbox-agent: the dead-man lease expired")
			syscall.Sync()
			syscall.Reboot(syscall.LINUX_REBOOT_CMD_RESTART)
		}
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

// shareData makes /data what the Docker runtime makes it before each start: a root
// that belongs to root with mode 1777, so no user moves another's folder, and
// desktop's folder, mode 0700, made before any command runs. One already there is
// left as it is, and hostbox-desktop refuses it unless it is desktop's alone.
func shareData() error {
	if err := syscall.Chown("/data", 0, 0); err != nil {
		return err
	}
	if err := syscall.Chmod("/data", 0o1777); err != nil {
		return err
	}
	owner := int(users["desktop"])
	if err := syscall.Mkdir("/data/desktop", 0o700); err != nil {
		if err == syscall.EEXIST {
			return nil
		}
		return err
	}
	return syscall.Lchown("/data/desktop", owner, owner)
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

// vsockListener is made by process 1 and handed to each server it starts, so a
// connection made while a server restarts waits in the backlog instead of failing.
func vsockListener() (*os.File, error) {
	socket, err := syscall.Socket(afVsock, syscall.SOCK_STREAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	sockaddrVM := [16]byte{afVsock, 0, 0, 0, 52, 0, 0, 0, 0xff, 0xff, 0xff, 0xff}
	pointer := uintptr(unsafe.Pointer(&sockaddrVM))
	if _, _, errno := syscall.Syscall(syscall.SYS_BIND, uintptr(socket), pointer, 16); errno != 0 {
		syscall.Close(socket)
		return nil, errno
	}
	if err := syscall.Listen(socket, syscall.SOMAXCONN); err != nil {
		syscall.Close(socket)
		return nil, err
	}
	return os.NewFile(uintptr(socket), "vsock"), nil
}

// heldListener is the listener process 1 passed as fd 3, made close-on-exec so no
// command inherits it.
func heldListener() *os.File {
	var name [16]byte
	size := uint32(len(name))
	_, _, errno := syscall.Syscall(syscall.SYS_GETSOCKNAME, 3,
		uintptr(unsafe.Pointer(&name)), uintptr(unsafe.Pointer(&size)))
	if errno != 0 || binary.NativeEndian.Uint16(name[:2]) != afVsock {
		return nil
	}
	syscall.CloseOnExec(3)
	return os.NewFile(3, "vsock")
}

func listenVsock(loopback bool) (func() (io.ReadWriteCloser, error), error) {
	listener := heldListener()
	if listener == nil {
		var err error
		if listener, err = vsockListener(); err != nil {
			return nil, err
		}
	}
	flags := uintptr(syscall.SOCK_CLOEXEC | syscall.SOCK_NONBLOCK)
	return func() (io.ReadWriteCloser, error) {
		var peer [16]byte
		size := uint32(len(peer))
		conn, _, errno := syscall.Syscall6(syscall.SYS_ACCEPT4, listener.Fd(),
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
	}, nil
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
