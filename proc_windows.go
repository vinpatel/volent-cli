//go:build windows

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

const (
	detachedProcess       = 0x00000008
	createNewProcessGroup = 0x00000200
	createNoWindow        = 0x08000000
)

func procMatches(pid int, want string) bool {
	return strings.Contains(procCommand(pid), want)
}

// procCommand is pid's command line, or "" when it is not running.
func procCommand(pid int) string {
	out, err := exec.Command("powershell", "-NoProfile", "-NonInteractive", "-Command",
		"(Get-CimInstance Win32_Process -Filter \"ProcessId="+strconv.Itoa(pid)+"\").CommandLine").Output()
	if err != nil {
		return ""
	}
	return string(out)
}

func stopProcess(pid int, grace time.Duration) {
	if p, err := os.FindProcess(pid); err == nil {
		p.Kill()
		p.Wait()
	}
}

func startDetached(prog string, args []string, errFile string, env []string) (int, error) {
	cmd := exec.Command(prog, args...)
	cmd.Env = append(os.Environ(), env...)
	ef, err := os.OpenFile(errFile, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return 0, err
	}
	defer ef.Close()
	cmd.Stdout, cmd.Stderr = ef, ef
	cmd.Dir = filepath.Dir(errFile)
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: detachedProcess | createNewProcessGroup | createNoWindow,
		HideWindow:    true,
	}
	if err := cmd.Start(); err != nil {
		return 0, err
	}
	pid := cmd.Process.Pid
	go cmd.Wait()
	return pid, nil
}

// takeLock opens the lock file with no sharing: a second opener fails until
// this process exits.
func takeLock() (func(), error) {
	return takeNamedLock("lock", "another volent up or down is running; try again in a moment")
}

func takeNamedLock(name, busy string) (func(), error) {
	root := getDirs().Root
	if err := os.MkdirAll(root, 0o700); err != nil {
		return nil, err
	}
	p, _ := syscall.UTF16PtrFromString(filepath.Join(root, name))
	h, err := syscall.CreateFile(p, syscall.GENERIC_READ|syscall.GENERIC_WRITE, 0, nil, syscall.OPEN_ALWAYS, syscall.FILE_ATTRIBUTE_NORMAL, 0)
	if err != nil {
		return nil, errors.New(busy)
	}
	return func() { syscall.CloseHandle(h) }, nil
}
