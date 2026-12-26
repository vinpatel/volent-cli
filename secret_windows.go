//go:build windows

package main

import (
	"fmt"
	"os"
)

// askSecret on Windows: hiding typed text needs the console API, which this
// stdlib-only build does not use. On a terminal it warns first; piping the key
// in (from a file, not a command line) keeps it off the screen.
func askSecret(prompt string) (string, error) {
	fi, err := os.Stdin.Stat()
	if err == nil && fi.Mode()&os.ModeCharDevice != 0 {
		warn("on Windows the key shows while you type; clear the screen after, or pipe it in from a file")
		fmt.Fprint(os.Stderr, "  "+prompt)
	}
	return readSecretLine(os.Stdin)
}
