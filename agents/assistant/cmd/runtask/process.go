package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Every wait for a child has a limit, so the answer is printed at most
// maxStop after the deadline, even when a child cannot be stopped.
const (
	stopGrace = 5 * time.Second        // kei-proxy's time to stop after SIGTERM
	killWait  = time.Second            // how long SIGKILL is tried
	pipeWait  = 500 * time.Millisecond // for output pipes a grandchild holds open after the child exits
	pollEvery = 50 * time.Millisecond  // how often runUntil checks whether the command is finished
	doneGrace = time.Second            // a finished command's time to stop after SIGTERM (Pi closes its log)
	// At the deadline Pi (or a model step) is killed, then kei-proxy is stopped.
	// Pi may have been given doneGrace just before it.
	maxStop = doneGrace + killWait + stopGrace + killWait
)

var errStillRunning = errors.New("the process could not be stopped")

// system is how run-task signals and lists processes. Tests replace it.
type system struct {
	kill  func(pid int, sig syscall.Signal) error
	procs func() []procInfo
}

var hostSystem = system{kill: syscall.Kill, procs: func() []procInfo { return readProcs("/proc") }}

// procInfo is one live process. pid and start together name it: a reused pid
// has another start time.
type procInfo struct {
	pid, ppid, pgrp, uid int
	start, name          string
}

func (p procInfo) same(q procInfo) bool { return p.pid == q.pid && p.start == q.start }

// readProcs lists the live processes in a /proc directory, without zombies.
// It reads stat and status only, never cmdline or environ.
func readProcs(dir string) []procInfo {
	stats, _ := filepath.Glob(filepath.Join(dir, "[0-9]*", "stat"))
	var out []procInfo
	for _, path := range stats {
		stat, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		status, err := os.ReadFile(filepath.Join(filepath.Dir(path), "status"))
		if err != nil {
			continue
		}
		if p, ok := parseProc(string(stat), string(status)); ok {
			out = append(out, p)
		}
	}
	return out
}

// parseProc reads /proc/<pid>/stat, "pid (name) state ppid pgrp ... start ...",
// where the name may hold spaces and parentheses, and the uid from status.
func parseProc(stat, status string) (procInfo, bool) {
	open, end := strings.IndexByte(stat, '('), strings.LastIndexByte(stat, ')')
	if open < 0 || end < open {
		return procInfo{}, false
	}
	f := strings.Fields(stat[end+1:])
	if len(f) < 20 || f[0] == "Z" || f[0] == "X" {
		return procInfo{}, false
	}
	_, uids, ok := strings.Cut(status, "\nUid:")
	uid := strings.Fields(uids)
	if !ok || len(uid) == 0 {
		return procInfo{}, false
	}
	p := procInfo{start: f[19], name: stat[open+1 : end]}
	for _, n := range []struct {
		to   *int
		from string
	}{{&p.pid, strings.TrimSpace(stat[:open])}, {&p.ppid, f[1]}, {&p.pgrp, f[2]}, {&p.uid, uid[0]}} {
		v, err := strconv.Atoi(n.from)
		if err != nil {
			return procInfo{}, false
		}
		*n.to = v
	}
	return p, true
}

// child is a started command, the leader of its own process group.
type child struct {
	sys  system
	name string
	pid  int
	self procInfo      // zero when the process list is not available
	seen []procInfo    // descendants found so far; they may lose their parent
	done chan struct{} // closed when Wait has returned
	err  error         // Wait's error, set before done is closed
	logf func(string, ...any)
}

// start starts cmd, which must not come from exec.CommandContext: only stop
// ends it.
func (s system) start(cmd *exec.Cmd, name string, logf func(string, ...any)) (*child, error) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.WaitDelay = pipeWait
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	c := &child{sys: s, name: name, pid: cmd.Process.Pid, done: make(chan struct{}), logf: logf}
	for _, p := range s.procs() {
		if p.pid == c.pid {
			c.self = p
		}
	}
	go func() {
		err := cmd.Wait()
		if errors.Is(err, exec.ErrWaitDelay) {
			err = nil // exit 0, with a pipe still held open by a grandchild
		}
		c.err = err
		close(c.done)
	}()
	return c, nil
}

// run runs cmd until it exits or ctx ends, then stops whatever is left of it.
// After errStillRunning, cmd's output writers may still be in use.
func (s system) run(ctx context.Context, cmd *exec.Cmd, name string, logf func(string, ...any)) error {
	return s.runUntil(ctx, cmd, name, logf, nil)
}

// runUntil is run, and also ends cmd, with doneGrace to stop, once finished
// (nil for never) reports true. finished is called until then, never after.
func (s system) runUntil(ctx context.Context, cmd *exec.Cmd, name string, logf func(string, ...any), finished func() bool) error {
	c, err := s.start(cmd, name, logf)
	if err != nil {
		return err
	}
	var tick <-chan time.Time
	if finished != nil {
		t := time.NewTicker(pollEvery)
		defer t.Stop()
		tick = t.C
	}
	grace := time.Duration(0)
wait:
	for {
		select {
		case <-c.done:
			break wait
		case <-ctx.Done():
			break wait
		case <-tick:
			if finished() {
				grace = doneGrace
				break wait
			}
		}
	}
	c.stop(grace)
	if !c.exited() {
		return errStillRunning
	}
	return c.err
}

func (c *child) exited() bool {
	select {
	case <-c.done:
		return true
	default:
		return false
	}
}

// stop ends the child and its descendants: SIGTERM and up to grace to exit
// (when grace is not 0), then SIGKILL for up to killWait. It reports whether
// all of them are gone, and logs the ones that are not.
func (c *child) stop(grace time.Duration) bool {
	if grace > 0 && !c.exited() {
		c.signal(syscall.SIGTERM)
		select {
		case <-c.done:
		case <-time.After(grace):
		}
	}
	for end := time.Now().Add(killWait); ; time.Sleep(20 * time.Millisecond) {
		left := c.signal(syscall.SIGKILL)
		if c.exited() && len(left) == 0 {
			return true
		}
		if time.Now().After(end) {
			c.logLeft(left)
			return false
		}
	}
}

// logLeft names processes by pid and short name, never by arguments.
func (c *child) logLeft(left []procInfo) {
	var names []string
	if !c.exited() {
		names = append(names, fmt.Sprintf("pid %d", c.pid))
	}
	for _, p := range left {
		names = append(names, fmt.Sprintf("pid %d %q", p.pid, p.name))
	}
	c.logf("%s could not be stopped, still running: %s", c.name, strings.Join(names, ", "))
}

// signal sends sig to the child's process group. An OpenShell sandbox refuses
// group signals ("operation not permitted"); then each descendant gets the
// signal, children first, and the child itself last. Descendants that left
// the group always get their own. It returns the descendants it found.
func (c *child) signal(sig syscall.Signal) []procInfo {
	found, alive := c.descendants()
	group := alive && c.sys.kill(-c.pid, sig) == nil
	for _, p := range found {
		if !group || p.pgrp != c.pid {
			_ = c.sys.kill(p.pid, sig)
		}
	}
	if alive && !group && !c.exited() {
		_ = c.sys.kill(c.pid, sig)
	}
	return found
}

// descendants returns the child's live descendants, children first, and
// whether the child itself is alive. A descendant has our uid and descends
// from the child, from one found earlier, or from a member of the child's
// group (whose own parent may be gone).
func (c *child) descendants() ([]procInfo, bool) {
	procs := c.sys.procs()
	alive := !c.exited()
	reused := false
	if c.self.pid != 0 && len(procs) > 0 {
		// Wait may have reaped the child already: trust only the same process.
		alive = alive && slices.ContainsFunc(procs, c.self.same)
		reused = slices.ContainsFunc(procs, func(p procInfo) bool { return p.pid == c.pid && !p.same(c.self) })
	}
	depth := map[int]int{}
	if alive {
		depth[c.pid] = 0
	}
	var found []procInfo
	for more := true; more; {
		more = false
		for _, p := range procs {
			if p.uid != os.Getuid() || p.pid == c.pid {
				continue
			}
			d, known := depth[p.pid]
			parent, ok := depth[p.ppid]
			switch {
			case ok && (!known || d < parent+1):
				depth[p.pid] = parent + 1
			case !known && ((p.pgrp == c.pid && !reused) || slices.ContainsFunc(c.seen, p.same)):
				depth[p.pid] = 1
			default:
				continue
			}
			more = true
			if !known {
				found = append(found, p)
			}
		}
	}
	slices.SortStableFunc(found, func(a, b procInfo) int { return depth[b.pid] - depth[a.pid] })
	c.seen = found
	return found, alive
}
