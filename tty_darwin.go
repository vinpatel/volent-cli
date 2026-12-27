//go:build darwin

package main

import (
	"os"
	"syscall"
	"unsafe"
)

// isTerminal: fd is a terminal (a tty answers TIOCGETA; /dev/null, a pipe or
// a file does not, though /dev/null is a character device too).
func isTerminal(f *os.File) bool {
	var t syscall.Termios
	_, _, e := syscall.Syscall(syscall.SYS_IOCTL, f.Fd(), syscall.TIOCGETA, uintptr(unsafe.Pointer(&t)))
	return e == 0
}
