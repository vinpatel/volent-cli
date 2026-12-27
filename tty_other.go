//go:build !linux && !darwin && !windows

package main

import "os"

// isTerminal: a character device that is not /dev/null.
func isTerminal(f *os.File) bool {
	st, err := f.Stat()
	if err != nil || st.Mode()&os.ModeCharDevice == 0 {
		return false
	}
	if n, err := os.Stat(os.DevNull); err == nil && os.SameFile(st, n) {
		return false
	}
	return true
}
