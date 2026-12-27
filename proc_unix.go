//go:build !windows

package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// procMatches: pid is alive and its command line contains want.
func procMatches(pid int, want string) bool {
	return strings.Contains(procCommand(pid), want)
}

// procCommand is pid's command line, or "" when it is not running.
func procCommand(pid int) string {
	if syscall.Kill(pid, 0) != nil {
		return ""
	}
	out, err := exec.Command("ps", "-ww", "-p", strconv.Itoa(pid), "-o", "command=").Output()
	if err != nil {
		return ""
	}
	return string(out)
}

func stopProcess(pid int, grace time.Duration) {
	syscall.Kill(pid, syscall.SIGTERM)
	for t := time.Now(); time.Since(t) < grace; time.Sleep(100 * time.Millisecond) {
		if syscall.Kill(pid, 0) != nil {
			return
		}
	}
	syscall.Kill(pid, syscall.SIGKILL)
}

// startDetached starts a process in its own session, so it outlives this one
// and a terminal closing does not take it down.
func startDetached(prog string, args []string, errFile string, env []string) (int, error) {
	cmd := exec.Command(prog, args...)
	cmd.Env = append(os.Environ(), env...)
	ef, err := os.OpenFile(errFile, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return 0, err
	}
	defer ef.Close()
	cmd.Stdout, cmd.Stderr = ef, ef
	cmd.Dir = filepath.Dir(errFile) // the node dir for QEMU and the keeper: short relative socket paths (macOS caps them at 104 bytes)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return 0, err
	}
	pid := cmd.Process.Pid
	// Reap it if it exits while this process is still around.
	go cmd.Wait()
	return pid, nil
}

// takeLock: one up/down at a time. The lock is released when this process
// exits, however it exits.
func takeLock() (func(), error) {
	return takeNamedLock("lock", "another volent up or down is running; try again in a moment")
}

func takeNamedLock(name, busy string) (func(), error) {
	root := getDirs().Root
	if err := os.MkdirAll(root, 0o700); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(filepath.Join(root, name), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, errors.New(busy)
	}
	return func() { f.Close() }, nil
}
