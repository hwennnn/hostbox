package main

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"os"
	"os/exec"
	"path/filepath"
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
	frameKillToken, frameKilled, killBound                        = 8, 23, 5 * time.Second
	seedBytes                                                     = 64
	maxPayload, stdinFrames                                       = 1 << 20, 4096
	hostCID, localCID, loopbackFlag                               = 2, 1, "--test-accept-vsock-loopback"
	msNosuid, msNodev, msNoexec                                   = 2, 4, 8
	exitGrace, pipeMost                                           = 100 * time.Millisecond, 1 << 20
	leasePath, leaseEvery, shortLeaseFlag                         = "/run/hostbox/lease", 5 * time.Second, "--test-short-lease"
	imageEnvPath, imageEnvMost                                    = "/etc/hostbox/env.json", 1 << 20
	imageVolumesPath, volumesMost, agentPath                      = "/etc/hostbox/volumes.json", 16, "/usr/local/bin/hostbox-agent"
	spill                                                         = "size=64m,nr_inodes=4096,mode=1777"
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

// makeDevLinks makes the links to a process's own descriptors that devtmpfs lacks and a
// container engine makes, so `<(...)`, /dev/stdin, and >/dev/stderr work in a microVM.
// An entry already there stays.
func makeDevLinks(dev string) error {
	var errs []error
	links := map[string]string{"fd": "/proc/self/fd", "stdin": "/proc/self/fd/0",
		"stdout": "/proc/self/fd/1", "stderr": "/proc/self/fd/2"}
	for name, target := range links {
		if err := os.Symlink(target, filepath.Join(dev, name)); err != nil && !errors.Is(err, fs.ErrExist) {
			errs = append(errs, err)
		}
	}
	return errors.Join(errs...)
}

// compactFreely has the guest's kernel compact its free pages in the background while
// more than 15% lie outside a whole 2 MiB block, the only blocks it reports to the
// balloon, so the host gets back what the guest frees. Its default of 20 waits for 90%.
func compactFreely(proc string) error {
	setting, err := os.OpenFile(filepath.Join(proc, "sys/vm/compaction_proactiveness"), os.O_WRONLY|os.O_TRUNC, 0)
	if err != nil {
		return err
	}
	_, err = setting.WriteString("100")
	return errors.Join(err, setting.Close())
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

// imageList is a JSON array of strings the export writes into the root, since a root
// carries no image config, read whole or not at all, and never blocking. A root
// exported before the file has none, and gives nil.
func imageList(path string) ([]string, error) {
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	var info os.FileInfo
	var content []byte
	var entries []string
	if err == nil {
		defer file.Close()
		info, err = file.Stat()
	}
	if err == nil && !info.Mode().IsRegular() {
		err = fmt.Errorf("%s is not a regular file (mode %v)", path, info.Mode())
	}
	if err == nil {
		content, err = io.ReadAll(io.LimitReader(file, imageEnvMost+1))
	}
	if err == nil && len(content) > imageEnvMost {
		err = fmt.Errorf("%s is over %d bytes", path, imageEnvMost)
	}
	if err == nil {
		err = json.Unmarshal(content, &entries)
	}
	return entries, err
}

// imageEnv is the image's Env, as NAME=value. One that cannot be read whole gives
// nothing, and the agent goes on.
func imageEnv(path string) []string {
	entries, err := imageList(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: the image's env is ignored:", err)
		return nil
	}
	var kept []string
	for _, entry := range entries {
		if name, _, ok := strings.Cut(entry, "="); ok && name != "" && !strings.ContainsRune(entry, 0) {
			kept = append(kept, entry)
		} else {
			fmt.Fprintf(os.Stderr, "hostbox-agent: the image's env entry %q is ignored\n", entry)
		}
	}
	return kept
}

// declaredPaths is where the agent mounts the tmpfs a Docker machine gets at each path
// the image declares a volume at, which the export lists, parents first: the first 16,
// each absolute and clean, but / and any that would cover or be in what the agent
// itself mounts or reads, its folder /etc/hostbox, or the agent the kernel runs. A
// root can be made by other means than the export, so the agent checks it too.
func declaredPaths(path string) []string {
	paths, err := imageList(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, "hostbox-agent: the image's volumes are ignored:", err)
		return nil
	}
	guarded := []string{"/etc/hostbox", agentPath}
	for _, m := range mountPlan() {
		guarded = append(guarded, m.target)
	}
	var kept []string
	for _, target := range paths {
		why := ""
		if !filepath.IsAbs(target) || filepath.Clean(target) != target || target == "/" {
			why = "it is not an absolute, clean path other than /"
		} else if len(kept) == volumesMost {
			why = fmt.Sprintf("only the first %d are", volumesMost)
		}
		for _, folder := range guarded {
			if why == "" && (within(target, folder) || within(folder, target)) {
				why = "it would cover or be in " + folder
			}
		}
		if why != "" {
			fmt.Fprintf(os.Stderr, "hostbox-agent: the image's volume %q is not mounted: %s\n", target, why)
		} else {
			kept = append(kept, target)
		}
	}
	return kept
}

func within(path, folder string) bool {
	return path == folder || strings.HasPrefix(path, folder+"/")
}

var theImagesEnv = sync.OnceValue(func() []string { return imageEnv(imageEnvPath) })

// commandEnv is what a container's exec gets: the default PATH, the image's Env over
// it, and the request's over both. Of a name given twice, exec keeps the last.
func commandEnv(image []string, req map[string]string) []string {
	env := append([]string{"PATH=" + os.Getenv("PATH")}, image...)
	for name, value := range req {
		env = append(env, name+"="+value)
	}
	return env
}

// launch is how the Docker runtime runs an argv for agent and desktop: bash's exec,
// which replaces bash, so the command keeps its argv[0], its pid, and its stdio.
var launch = []string{"-c", `exec -- "$@"`, "bash"}

// wrapped is whether a command starts through launch: a bare name whose PATH, the last
// in its env, is not the agent's own. bash then finds the name on that PATH as the
// command's user, with the kernel's own checks. Anything else starts as it always has.
func wrapped(name string, env []string) bool {
	path := ""
	for _, entry := range env {
		if value, ok := strings.CutPrefix(entry, "PATH="); ok {
			path = value
		}
	}
	return name != "bash" && !strings.Contains(name, "/") && path != os.Getenv("PATH")
}

// started is a command this serving child started and has not yet reaped. Every
// connection is served here, so a later one can end a command another started.
type started struct {
	kill  func()
	ended chan struct{}
	exit  []byte
}

// commands maps each command, from before it starts, to its HOSTBOX_EXEC token.
var commands sync.Map

// killedTokens are the last tokens a kill named, so a command whose request is read
// only after its kill never starts.
var killedTokens = struct {
	sync.Mutex
	seen  map[string]bool
	order []string
}{seen: map[string]bool{}}

func tokenKilled(token string, mark bool) bool {
	killedTokens.Lock()
	defer killedTokens.Unlock()
	if mark && !killedTokens.seen[token] {
		killedTokens.seen[token] = true
		if killedTokens.order = append(killedTokens.order, token); len(killedTokens.order) > 4096 {
			delete(killedTokens.seen, killedTokens.order[0])
			killedTokens.order = killedTokens.order[1:]
		}
	}
	return killedTokens.seen[token]
}

// killToken kills the group of each command started with the token, and answers with
// its exit once it is reaped, with nothing when none runs, or with 1 when one still
// runs at the bound.
func killToken(conn io.Writer, token string) {
	tokenKilled(token, true) // before the look, so a start sees one or the other
	var found []*started
	commands.Range(func(command, carried any) bool {
		if carried == token {
			found = append(found, command.(*started))
		}
		return true
	})
	reply, bound := []byte{}, time.After(killBound)
	for _, command := range found {
		command.kill()
		select {
		case <-command.ended:
			reply = command.exit
		case <-bound:
			reply = []byte{1}
		}
		if len(reply) == 1 {
			break
		}
	}
	stream{&sync.Mutex{}, conn, frameKilled}.Write(reply)
}

func exitOf(state *os.ProcessState, timedOut bool, kills string) []byte {
	status := state.Sys().(syscall.WaitStatus)
	var flags byte
	if (status.Signal() == syscall.SIGKILL || status.ExitStatus() == 137) && oomKills() != kills {
		flags = 2
	}
	switch {
	case timedOut:
		return []byte{124, 0, 1 | flags}
	case status.Signaled():
		return []byte{byte(128 + status.Signal()), byte(status.Signal()), flags}
	default:
		return []byte{byte(status.ExitStatus()), 0, flags}
	}
}

func run(conn io.ReadWriteCloser, req request, uid uint32) {
	kills := oomKills()
	env := commandEnv(theImagesEnv(), req.Env)
	cmd := exec.Command(req.Argv[0], req.Argv[1:]...)
	if wrapped(req.Argv[0], env) {
		// A root with no bash starts the name as it would on the agent's PATH.
		if bash := exec.Command("bash", slices.Concat(launch, req.Argv)...); bash.Err == nil {
			cmd = bash
		}
	}
	cmd.Dir, cmd.Env = req.Cwd, env
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if os.Getuid() == 0 {
		cmd.SysProcAttr.Credential = &syscall.Credential{Uid: uid, Gid: uid}
	}
	turn := &sync.Mutex{}
	stderr, exit := stream{turn, conn, frameStderr}, stream{turn, conn, frameExit}
	finished := make(chan struct{})
	defer close(finished)
	defer time.Sleep(exitGrace)
	var starting sync.Mutex // a kill before the start is kept for it
	var pid int
	var killed bool
	kill := func() {
		starting.Lock()
		defer starting.Unlock()
		if killed = true; pid > 0 {
			syscall.Kill(-pid, syscall.SIGKILL)
		}
	}
	self := &started{kill: kill, ended: make(chan struct{})}
	token, carried := req.Env["HOSTBOX_EXEC"]
	if carried {
		commands.Store(self, token)
		defer commands.Delete(self)
	}
	if carried && tokenKilled(token, false) {
		self.exit = []byte{137, 9, 0}
		close(self.ended)
		exit.Write(self.exit)
		return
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
		starting.Lock()
		if err = cmd.Start(); err == nil {
			if pid = cmd.Process.Pid; killed {
				syscall.Kill(-pid, syscall.SIGKILL)
			}
		}
		starting.Unlock()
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
		if state != nil {
			self.exit = exitOf(state, timedOut.Load(), kills)
		}
		commands.Delete(self) // reaped: its pid may be another's from here
		if state != nil {
			close(self.ended)
		}
		for _, output := range outputs {
			output.SetReadDeadline(time.Now().Add(exitGrace))
		}
		pumps.Wait()
	}
	if state == nil {
		self.exit = []byte{127, 0, 0}
		close(self.ended)
		stderr.Write([]byte("hostbox-agent: " + err.Error() + "\n"))
		exit.Write(self.exit)
		return
	}
	exit.Write(self.exit)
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
	case kind == frameKillToken:
		if len(payload) > 0 {
			killToken(conn, string(payload))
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
