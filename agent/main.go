package main

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	frameExec, frameStdin, frameKill, frameOpenStream, frameStats = 1, 2, 3, 4, 5
	frameClock, frameReseed, frameStdout, frameStderr, frameExit  = 6, 7, 16, 17, 18
	frameStreamOpen, frameStatsResult, frameClockSet, frameSeeded = 19, 20, 21, 22
	seedBytes                                                     = 64
	maxPayload, stdinFrames                                       = 1 << 20, 4096
	hostCID, localCID, loopbackFlag                               = 2, 1, "--test-accept-vsock-loopback"
	msNosuid, msNodev, msNoexec                                   = 2, 4, 8
	exitGrace, pipeMost                                           = 100 * time.Millisecond, 1 << 20
	leasePath, leaseEvery, shortLeaseFlag                         = "/run/hostbox/lease", 5 * time.Second, "--test-short-lease"
)

var users = map[string]uint32{"agent": 1000, "init": 1001, "desktop": 1002}

type mount struct {
	source, target, fstype string
	flags                  uintptr
	data                   string
}

func mountPlan() []mount {
	return []mount{{"proc", "/proc", "proc", 0, ""}, {"sys", "/sys", "sysfs", 0, ""}, {"dev", "/dev", "devtmpfs", 0, ""},
		{"shm", "/dev/shm", "tmpfs", 0, ""}, {"tmp", "/tmp", "tmpfs", 0, ""},
		{"run", "/run", "tmpfs", msNosuid | msNodev | msNoexec, "size=16m,uid=1001,gid=1001,mode=0755"},
		{"desktop", "/run/hostbox-desktop", "tmpfs", msNosuid | msNodev | msNoexec, "size=1m,nr_inodes=64,uid=1002,gid=1002,mode=0700"},
		{"/dev/vdb", "/data", "ext4", msNosuid | msNodev, ""}}
}

// leaseWatch counts the checks in a row that found the dead-man lease unchanged. It
// reads no clock, so a guest restored from a memory image keeps the time it had left.
type leaseWatch struct {
	checks int
	last   time.Time
	still  int
}

// leaseChecks is 60 checks, 300 seconds. The flag that shortens it to 30 seconds for a
// test comes only on the kernel command line, which hostboxd writes and a guest cannot.
func leaseChecks(args []string) int {
	if slices.Contains(args, shortLeaseFlag) {
		return 6
	}
	return 60
}

func (w *leaseWatch) expired(changed time.Time) bool {
	if !changed.Equal(w.last) {
		w.last, w.still = changed, 0
		return false
	}
	w.still++
	return w.still >= w.checks
}

type request struct {
	Argv           []string          `json:"argv"`
	Cwd            string            `json:"cwd"`
	Env            map[string]string `json:"env"`
	User           string            `json:"user"`
	TimeoutSeconds int               `json:"timeout_seconds"`
	Port           int               `json:"port"`
	Path           string            `json:"path"`
}

func (r request) target() (network, address string, uid uint32, ok bool) {
	if r.Path == "" && r.User == "" && r.Port > 0 && r.Port < 1<<16 {
		return "tcp", "127.0.0.1:" + strconv.Itoa(r.Port), users["agent"], true
	}
	uid, known := users[r.User]
	return "unix", r.Path, uid, known && r.Port == 0 && strings.HasPrefix(r.Path, "/")
}

func readFrame(r io.Reader) (byte, []byte, error) {
	var header [5]byte
	if _, err := io.ReadFull(r, header[:]); err != nil {
		return 0, nil, err
	}
	size := binary.BigEndian.Uint32(header[1:])
	if size > maxPayload {
		return 0, nil, errors.New("frame over the limit")
	}
	payload := make([]byte, size)
	_, err := io.ReadFull(r, payload)
	return header[0], payload, err
}

type stream struct {
	*sync.Mutex
	conn io.Writer
	kind byte
}

func (s stream) Write(payload []byte) (int, error) {
	s.Lock()
	defer s.Unlock()
	message := binary.BigEndian.AppendUint32([]byte{s.kind}, uint32(len(payload)))
	s.conn.Write(append(message, payload...))
	return len(payload), nil
}

// After the deadline it stops at an empty pipe or at the most a pipe can hold: a reader
// slower than exitGrace still gets the output, and a process left writing cannot hold
// the exit frame back.
func pump(pipe *os.File, to io.Writer) {
	defer pipe.Close()
	buffer := make([]byte, 32<<10)
	var err error
	for err == nil {
		var n int
		if n, err = pipe.Read(buffer); n > 0 {
			to.Write(buffer[:n])
		}
	}
	if !errors.Is(err, os.ErrDeadlineExceeded) {
		return
	}
	pipe.SetReadDeadline(time.Time{})
	raw, _ := pipe.SyscallConn()
	raw.Read(func(fd uintptr) bool {
		for left := pipeMost; left > 0; {
			n, _ := syscall.Read(int(fd), buffer)
			if n <= 0 {
				break
			}
			to.Write(buffer[:n])
			left -= n
		}
		return true
	})
}

func control(conn io.ReadWriteCloser, stdin io.WriteCloser, kill func(), finished <-chan struct{}) {
	feed := make(chan []byte, stdinFrames)
	var held atomic.Int64
	buffer := func(payload []byte) bool {
		if held.Add(int64(len(payload))) > maxPayload || len(feed) == stdinFrames {
			return false
		}
		feed <- payload
		return true
	}
	go func() {
		for {
			select {
			case payload := <-feed:
				stdin.Write(payload)
				held.Add(-int64(len(payload)))
				if len(payload) == 0 {
					stdin.Close()
				}
			case <-finished:
				return
			}
		}
	}()
	for {
		kind, payload, err := readFrame(conn)
		switch {
		case err == nil && kind == frameStdin && buffer(payload):
		case err == nil && kind == frameKill && len(payload) == 0:
			kill()
		default:
			conn.Close()
			return
		}
	}
}

func oomKills() string {
	content, _ := os.ReadFile("/proc/vmstat")
	_, rest, _ := strings.Cut(string(content), "\noom_kill ")
	count, _, _ := strings.Cut(rest, "\n")
	return count
}

func run(conn io.ReadWriteCloser, req request, uid uint32) {
	kills := oomKills()
	cmd := exec.Command(req.Argv[0], req.Argv[1:]...)
	cmd.Dir = req.Cwd
	cmd.Env = []string{"PATH=" + os.Getenv("PATH")}
	for name, value := range req.Env {
		cmd.Env = append(cmd.Env, name+"="+value)
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if os.Getuid() == 0 {
		cmd.SysProcAttr.Credential = &syscall.Credential{Uid: uid, Gid: uid}
	}
	turn := &sync.Mutex{}
	stderr, exit := stream{turn, conn, frameStderr}, stream{turn, conn, frameExit}
	finished := make(chan struct{})
	defer close(finished)
	defer time.Sleep(exitGrace)
	kill := func() {
		if cmd.Process != nil {
			syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		}
	}
	stdoutPipe, stdoutErr := cmd.StdoutPipe()
	stderrPipe, stderrErr := cmd.StderrPipe()
	stdin, stdinErr := cmd.StdinPipe()
	err := errors.Join(stdoutErr, stderrErr, stdinErr)
	if err == nil {
		defer stdin.Close()
		// As runc does: a command may open its own stdio again, as scrot opens
		// /dev/stdout, and a pipe made by root lets no other user open it.
		for _, end := range []any{stdoutPipe, stderrPipe, cmd.Stdin} {
			if file, ok := end.(*os.File); ok && os.Getuid() == 0 {
				file.Chown(int(uid), int(uid))
			}
		}
		err = cmd.Start()
		go control(conn, stdin, kill, finished)
	}
	var timedOut atomic.Bool
	var state *os.ProcessState
	if err == nil {
		outputs := []*os.File{stdoutPipe.(*os.File), stderrPipe.(*os.File)}
		var pumps sync.WaitGroup
		pumps.Go(func() { pump(outputs[0], stream{turn, conn, frameStdout}) })
		pumps.Go(func() { pump(outputs[1], stderr) })
		timer := time.AfterFunc(time.Duration(req.TimeoutSeconds)*time.Second, func() {
			timedOut.Store(true)
			kill()
		})
		state, err = cmd.Process.Wait()
		timer.Stop()
		for _, output := range outputs {
			output.SetReadDeadline(time.Now().Add(exitGrace))
		}
		pumps.Wait()
	}
	if state == nil {
		stderr.Write([]byte("hostbox-agent: " + err.Error() + "\n"))
		exit.Write([]byte{127, 0, 0})
		return
	}
	status := state.Sys().(syscall.WaitStatus)
	var flags byte
	if (status.Signal() == syscall.SIGKILL || status.ExitStatus() == 137) && oomKills() != kills {
		flags = 2
	}
	switch {
	case timedOut.Load():
		exit.Write([]byte{124, 0, 1 | flags})
	case status.Signaled():
		exit.Write([]byte{byte(128 + status.Signal()), byte(status.Signal()), flags})
	default:
		exit.Write([]byte{byte(status.ExitStatus()), 0, flags})
	}
}

func relay(conn io.ReadWriteCloser, target net.Conn) {
	defer target.Close()
	stream{&sync.Mutex{}, conn, frameStreamOpen}.Write(nil)
	go func() {
		io.Copy(target, conn)
		target.Close()
	}()
	io.Copy(conn, target)
}

func scan(name, format string, values ...any) error {
	content, err := os.ReadFile("/proc/" + name)
	if err == nil {
		_, err = fmt.Sscanf(string(content), format, values...)
	}
	return err
}

func stats(conn io.Writer) {
	var c [7]int64
	var total, free, available, running, tasks int64
	var skip string
	used := int64(-1)
	err := errors.Join(
		scan("stat", "cpu %d %d %d %d %d %d %d", &c[0], &c[1], &c[2], &c[3], &c[4], &c[5], &c[6]),
		scan("meminfo", "MemTotal: %d kB\nMemFree: %d kB\nMemAvailable: %d kB", &total, &free, &available),
		scan("loadavg", "%s %s %s %d/%d", &skip, &skip, &skip, &running, &tasks))
	if err != nil {
		return
	}
	var disk syscall.Statfs_t
	if syscall.Statfs("/data", &disk) == nil {
		used = int64(disk.Blocks-disk.Bfree) * int64(disk.Bsize)
	}
	var payload []byte
	busy := c[0] + c[1] + c[2] + c[5] + c[6]
	for _, value := range []int64{busy * 10000, (total - available) << 10, total << 10, tasks, used} {
		payload = binary.BigEndian.AppendUint64(payload, uint64(value))
	}
	stream{&sync.Mutex{}, conn, frameStatsResult}.Write(payload)
}

// clockValue reads the host's wall clock, nanoseconds since the epoch, which hostboxd
// sends after a boot and a restore: a guest's clock stands still while it is suspended.
func clockValue(payload []byte) (syscall.Timeval, bool) {
	if len(payload) != 8 {
		return syscall.Timeval{}, false
	}
	nanoseconds := int64(binary.BigEndian.Uint64(payload))
	return syscall.NsecToTimeval(nanoseconds), nanoseconds > 0
}

// setClock answers nothing once the clock is set, and the guest's own clock when the
// kernel refuses: an agent that knows the frame always answers it.
func setClock(now syscall.Timeval) []byte {
	if syscall.Settimeofday(&now) == nil {
		return nil
	}
	return binary.BigEndian.AppendUint64(nil, uint64(time.Now().UnixNano()))
}

// kernelRandom is the guest kernel's random pool, given a struct rand_pool_info.
type kernelRandom interface {
	addEntropy(info []byte) error
	reseed() error
}

// poolInfo is struct rand_pool_info: the bits credited, the size in bytes, the bytes.
func poolInfo(seed []byte) []byte {
	info := binary.NativeEndian.AppendUint32(nil, uint32(len(seed)*8))
	info = binary.NativeEndian.AppendUint32(info, uint32(len(seed)))
	return append(info, seed...)
}

// reseedWith answers nothing once the kernel has the seed and has reseeded, and the
// errno of the first step it refused.
func reseedWith(pool kernelRandom, seed []byte) []byte {
	err := pool.addEntropy(poolInfo(seed))
	if err == nil {
		err = pool.reseed()
	}
	if err == nil {
		return nil
	}
	errno := syscall.ENOSYS
	if errors.As(err, &errno) && (errno == 0 || errno > 255) {
		errno = syscall.ENOSYS
	}
	return []byte{byte(errno)}
}

func serve(conn io.ReadWriteCloser) {
	defer conn.Close()
	kind, payload, err := readFrame(conn)
	var req request
	switch {
	case err != nil:
	case kind == frameStats && len(payload) == 0:
		stats(conn)
	case kind == frameClock:
		if now, ok := clockValue(payload); ok {
			stream{&sync.Mutex{}, conn, frameClockSet}.Write(setClock(now))
		}
	case kind == frameReseed:
		if len(payload) == seedBytes {
			stream{&sync.Mutex{}, conn, frameSeeded}.Write(reseedWith(guestRandom{}, payload))
		}
	case json.Unmarshal(payload, &req) != nil:
	case kind == frameExec:
		if uid, known := users[req.User]; known && len(req.Argv) > 0 && req.TimeoutSeconds > 0 {
			run(conn, req, uid)
		}
	case kind == frameOpenStream:
		if network, address, uid, ok := req.target(); ok {
			if target, err := dialAs(network, address, uid); err == nil {
				relay(conn, target)
			}
		}
	}
}

func mayConnect(peer uint32, loopback bool) bool {
	return peer == hostCID || loopback && peer == localCID
}

func serverArgs(args []string) []string {
	if slices.Contains(args, loopbackFlag) {
		return []string{loopbackFlag}
	}
	return nil
}

func listen() (func() (io.ReadWriteCloser, error), error) {
	if len(os.Args) == 1 || os.Args[1] == loopbackFlag {
		return listenVsock(len(os.Args) > 1)
	}
	listener, err := net.Listen("unix", os.Args[1])
	return func() (io.ReadWriteCloser, error) { return listener.Accept() }, err
}

func main() {
	becomeInit()
	accept, err := listen()
	if err != nil {
		panic(err)
	}
	for {
		if conn, err := accept(); err == nil {
			go serve(conn)
		}
	}
}
