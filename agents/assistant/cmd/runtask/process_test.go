package main

import (
	"bytes"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// testSystem is the real one, with ps in place of /proc on a Mac.
var testSystem = func() system {
	s := hostSystem
	if runtime.GOOS != "linux" {
		s.procs = psProcs
	}
	return s
}()

func psProcs() []procInfo {
	out, _ := exec.Command("ps", "-axo", "pid=,ppid=,pgid=,uid=,stat=,lstart=,ucomm=").Output()
	var ps []procInfo
	for line := range strings.Lines(string(out)) {
		f := strings.Fields(line)
		if len(f) < 11 || strings.HasPrefix(f[4], "Z") {
			continue
		}
		n := func(i int) int { v, _ := strconv.Atoi(f[i]); return v }
		ps = append(ps, procInfo{pid: n(0), ppid: n(1), pgrp: n(2), uid: n(3), start: strings.Join(f[5:10], " "), name: f[10]})
	}
	return ps
}

// sandboxSignals refuses group signals, as an OpenShell sandbox does, and
// every signal when all is set. It records the pids that were signalled.
type sandboxSignals struct {
	mu      sync.Mutex
	all     bool
	refused int
	sent    []int
}

func (s *sandboxSignals) system() system {
	sys := testSystem
	sys.kill = func(pid int, sig syscall.Signal) error {
		s.mu.Lock()
		defer s.mu.Unlock()
		if pid < 0 || s.all {
			s.refused++
			return syscall.EPERM
		}
		s.sent = append(s.sent, pid)
		return syscall.Kill(pid, sig)
	}
	return sys
}

func pidIn(t *testing.T, path string) int {
	t.Helper()
	for range 100 {
		b, _ := os.ReadFile(path)
		if pid, err := strconv.Atoi(strings.TrimSpace(string(b))); err == nil {
			return pid
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("no pid in %s", path)
	return 0
}

func running(pid int) bool {
	for _, p := range testSystem.procs() {
		if p.pid == pid {
			return true
		}
	}
	return false
}

// bystander is a process of ours that run-task did not start.
func bystander(t *testing.T) int {
	t.Helper()
	cmd := exec.Command("sleep", "120")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { cmd.Process.Kill(); cmd.Wait() })
	return cmd.Process.Pid
}

func (s *sandboxSignals) check(t *testing.T, other int) {
	t.Helper()
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.refused == 0 {
		t.Fatal("the fake refused nothing: the group was not tried")
	}
	for _, pid := range s.sent {
		if pid == other || pid == os.Getpid() || pid <= 1 {
			t.Fatalf("signalled pid %d, which is not a descendant", pid)
		}
	}
	if !running(other) {
		t.Fatal("an unrelated process is gone")
	}
}

// The first run in a real sandbox: Pi finished, then run-task waited for
// kei-proxy forever.
func TestGroupSignalsRefusedNormalEnd(t *testing.T) {
	r, s, other := newRig(t, ""), &sandboxSignals{}, bystander(t)
	r.l.Sys = s.system()
	start := time.Now()
	code, o, raw, log := r.run(t, goodInput)
	if code != 0 || o.Status != "ok" || !strings.Contains(log, "kei-proxy stopped") {
		t.Fatalf("exit %d %s\n%s", code, raw, log)
	}
	if took := time.Since(start); took > r.l.Deadline {
		t.Fatalf("took %s", took)
	}
	if _, err := os.Stat(filepath.Join(r.work, "proxy-stopped")); err != nil {
		t.Fatal("kei-proxy did not stop by SIGTERM")
	}
	s.check(t, other)
}

func TestGroupSignalsRefusedAtTheDeadline(t *testing.T) {
	r, s, other := newRig(t, "pi-stubborn"), &sandboxSignals{}, bystander(t)
	r.l.Sys = s.system()
	r.l.Deadline = 4 * time.Second
	start := time.Now()
	code, o, raw, log := r.run(t, goodInput)
	if code != 1 || reason(o) != "timeout" {
		t.Fatalf("exit %d %s\n%s", code, raw, log)
	}
	if took := time.Since(start); took > r.l.Deadline+maxStop {
		t.Fatalf("took %s", took)
	}
	for _, f := range []string{"pi-pid", "pi-child"} {
		if pid := pidIn(t, filepath.Join(r.work, f)); running(pid) {
			t.Errorf("%s (%d) is still running", f, pid)
		}
	}
	s.check(t, other)
}

func TestAnswerDoesNotWaitForAnUnstoppableChild(t *testing.T) {
	r, s := newRig(t, "pi-stubborn"), &sandboxSignals{all: true}
	r.l.Sys = s.system()
	r.l.Deadline = 4 * time.Second
	var mine []int
	t.Cleanup(func() {
		for _, pid := range mine {
			syscall.Kill(pid, syscall.SIGKILL)
		}
	})
	start := time.Now()
	code, o, raw, log := r.run(t, goodInput)
	took := time.Since(start)
	for _, p := range testSystem.procs() {
		if p.ppid == os.Getpid() && p.pgrp == p.pid {
			mine = append(mine, p.pid) // Pi and kei-proxy
		}
	}
	mine = append(mine, pidIn(t, filepath.Join(r.work, "pi-child")))
	if code != 1 || reason(o) != "timeout" {
		t.Fatalf("exit %d %s\n%s", code, raw, log)
	}
	if took > r.l.Deadline+maxStop+time.Second {
		t.Fatalf("took %s", took)
	}
	for _, want := range []string{"pi could not be stopped, still running: pid ", "kei-proxy could not be stopped, still running: pid "} {
		if !strings.Contains(log, want) {
			t.Errorf("log lacks %q:\n%s", want, log)
		}
	}
	if strings.Contains(log, "podcast") || strings.Contains(log, "Run id") {
		t.Error("the log holds Pi's arguments")
	}
}

// A grandchild that keeps Pi's output pipe open after Pi exits delays the
// answer by pipeWait, not until the grandchild ends, and is stopped.
func TestPiLeavesAChild(t *testing.T) {
	for name, sys := range map[string]system{"group": testSystem, "refused": (&sandboxSignals{}).system()} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t, "pi-leaves-child")
			r.l.Sys = sys
			start := time.Now()
			code, o, raw, log := r.run(t, goodInput)
			if code != 0 || o.Status != "ok" {
				t.Fatalf("exit %d %s\n%s", code, raw, log)
			}
			if took := time.Since(start); took > 10*time.Second {
				t.Fatalf("took %s", took)
			}
			if pid := pidIn(t, filepath.Join(r.work, "pi-child")); running(pid) {
				t.Fatal("Pi's child is still running")
			}
		})
	}
}

func TestStdinLeftOpen(t *testing.T) {
	r := newRig(t, "")
	r.l.Deadline = 300 * time.Millisecond
	in, w := io.Pipe()
	defer w.Close()
	var out, errb bytes.Buffer
	if code := run(in, &out, &errb, nil, r.l); code != 2 || out.Len() != 0 {
		t.Fatalf("exit %d %q", code, out.String())
	}
}

func TestParseProc(t *testing.T) {
	const rest = " S 10 12 12 0 -1 4194560 1 0 0 0 1 1 0 0 20 0 1 0 98765 1000 20"
	const status = "Name:\tx\nUid:\t1000\t1001\t1001\t1001\nGid:\t1\n"
	p, ok := parseProc("12 (a) b (c))"+rest, status)
	if want := (procInfo{pid: 12, ppid: 10, pgrp: 12, uid: 1000, start: "98765", name: "a) b (c)"}); !ok || p != want {
		t.Fatalf("%+v %v", p, ok)
	}
	for name, in := range map[string][2]string{
		"zombie": {"12 (a) Z" + rest[2:], status}, "short": {"12 (a) S 1", status}, "empty": {"", ""}, "no uid": {"12 (a)" + rest, "Name:\tx\n"},
	} {
		if _, ok := parseProc(in[0], in[1]); ok {
			t.Errorf("%s accepted", name)
		}
	}
}

// Which processes count as descendants, and in which order.
func TestDescendants(t *testing.T) {
	me := os.Getuid()
	self := procInfo{pid: 10, ppid: 1, pgrp: 10, uid: me, start: "a"}
	procs := []procInfo{
		self,
		{pid: 11, ppid: 10, pgrp: 10, uid: me, start: "b"},
		{pid: 12, ppid: 11, pgrp: 12, uid: me, start: "c"},     // left the group
		{pid: 13, ppid: 1, pgrp: 10, uid: me, start: "d"},      // its parent is gone
		{pid: 14, ppid: 10, pgrp: 10, uid: me + 1, start: "e"}, // another user
		{pid: 15, ppid: 1, pgrp: 15, uid: me, start: "f"},      // unrelated
	}
	c := &child{pid: 10, self: self, done: make(chan struct{})}
	c.sys.procs = func() []procInfo { return procs }
	pids := func() (string, bool) {
		found, alive := c.descendants()
		var s []string
		for _, p := range found {
			s = append(s, strconv.Itoa(p.pid))
		}
		return strings.Join(s, " "), alive
	}
	if got, alive := pids(); got != "12 11 13" || !alive {
		t.Fatalf("%q alive=%v", got, alive)
	}
	// The child is gone and its pid belongs to a new process with its own
	// group; 12 is known from before; 11's pid was reused.
	procs = []procInfo{
		{pid: 10, ppid: 1, pgrp: 10, uid: me, start: "x"},
		{pid: 16, ppid: 10, pgrp: 10, uid: me, start: "y"},
		{pid: 11, ppid: 1, pgrp: 11, uid: me, start: "z"},
		{pid: 12, ppid: 1, pgrp: 12, uid: me, start: "c"},
	}
	if got, alive := pids(); got != "12" || alive {
		t.Fatalf("after the pid was reused: %q alive=%v", got, alive)
	}
}
