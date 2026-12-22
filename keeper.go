package main

import (
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// The log keeper is a small helper process that lives as long as the volary.
// It listens BEFORE QEMU starts, so no console output is lost, and keeps the
// console log bounded: serial.log up to 4 MiB, then it becomes serial.log.1
// (8 MiB at most in all). On Windows it also serves the metadata service.

const logCap = 4 << 20

// startLogKeeper starts the keeper and returns QEMU's -chardev for the serial port.
func startLogKeeper() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	d := getDirs().Node
	os.Remove(nodeFile("keeper.ready"))
	pid, err := startDetached(exe, []string{"_logkeeper", d}, nodeFile("keeper.err"), nil)
	if err != nil {
		return "", fmt.Errorf("could not start the log keeper: %v", err)
	}
	os.WriteFile(nodeFile("keeper.pid"), []byte(strconv.Itoa(pid)+"\n"), 0o600)
	for i := 0; i < 100; i++ {
		if b, err := os.ReadFile(nodeFile("keeper.ready")); err == nil && len(b) > 0 {
			if runtime.GOOS == "windows" {
				return "socket,id=ser0,host=127.0.0.1,port=" + strings.TrimSpace(string(b)), nil
			}
			return "socket,id=ser0,path=serial.sock", nil
		}
		time.Sleep(50 * time.Millisecond)
	}
	return "", errors.New("the log keeper did not start")
}

func stopLogKeeper() {
	b, err := os.ReadFile(nodeFile("keeper.pid"))
	if err != nil {
		return
	}
	pid, _ := strconv.Atoi(strings.TrimSpace(string(b)))
	if pid > 1 && procMatches(pid, "_logkeeper") {
		stopProcess(pid, 3*time.Second)
	}
	os.Remove(nodeFile("keeper.pid"))
}

func runLogKeeper(args []string) error {
	if len(args) != 1 {
		return errors.New("usage: volent _logkeeper <node-dir>")
	}
	dir := args[0]
	var l net.Listener
	var err error
	var ready string
	if runtime.GOOS == "windows" {
		if l, err = net.Listen("tcp", "127.0.0.1:0"); err != nil {
			return err
		}
		ready = strconv.Itoa(l.Addr().(*net.TCPAddr).Port)
		il, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			return err
		}
		os.WriteFile(filepath.Join(dir, "imds.port"), []byte(strconv.Itoa(il.Addr().(*net.TCPAddr).Port)+"\n"), 0o600)
		go serveIMDSListener(dir, il)
	} else {
		// Relative to the node directory (this process runs there).
		sock := "serial.sock"
		os.Remove(sock)
		if l, err = net.Listen("unix", sock); err != nil {
			return err
		}
		os.Chmod(sock, 0o600)
		ready = "unix"
	}
	os.WriteFile(filepath.Join(dir, "keeper.ready"), []byte(ready), 0o600)

	// QEMU connects once; if it never does (it failed to start), give up.
	type res struct {
		c   net.Conn
		err error
	}
	ch := make(chan res, 1)
	go func() { c, err := l.Accept(); ch <- res{c, err} }()
	var conn net.Conn
	select {
	case r := <-ch:
		if r.err != nil {
			return r.err
		}
		conn = r.c
	case <-time.After(60 * time.Second):
		return errors.New("QEMU never connected")
	}
	l.Close()
	defer conn.Close()

	logPath := filepath.Join(dir, "serial.log")
	f, err := os.OpenFile(logPath, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	written := 0
	buf := make([]byte, 32<<10)
	for {
		n, err := conn.Read(buf)
		if n > 0 {
			if written+n > logCap {
				f.Close()
				os.Rename(logPath, logPath+".1")
				if f, err = os.OpenFile(logPath, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600); err != nil {
					return err
				}
				written = 0
			}
			f.Write(buf[:n])
			written += n
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			break
		}
	}
	f.Close()
	return nil
}
