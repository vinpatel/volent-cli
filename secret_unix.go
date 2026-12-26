//go:build !windows

package main

import (
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"syscall"
)

// askSecret asks for a secret on the terminal without showing it (echo off
// through stty, which gets only "-echo"/"echo", never the secret). When
// standard input is not a terminal, the secret is read from it silently.
// The secret never goes in argv or the environment.
func askSecret(prompt string) (string, error) {
	fi, err := os.Stdin.Stat()
	if err != nil || fi.Mode()&os.ModeCharDevice == 0 {
		return readSecretLine(os.Stdin)
	}
	fmt.Fprint(os.Stderr, "  "+prompt)
	off := exec.Command("stty", "-echo")
	off.Stdin = os.Stdin
	if err := off.Run(); err != nil {
		return "", fmt.Errorf("could not hide typing on this terminal; pipe the key in instead")
	}
	restore := func() {
		on := exec.Command("stty", "echo")
		on.Stdin = os.Stdin
		on.Run()
	}
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, os.Interrupt, syscall.SIGTERM)
	done := make(chan struct{})
	go func() {
		select {
		case <-sig:
			restore()
			fmt.Fprintln(os.Stderr)
			os.Exit(130)
		case <-done:
		}
	}()
	s, err := readSecretLine(os.Stdin)
	close(done)
	signal.Stop(sig)
	restore()
	fmt.Fprintln(os.Stderr)
	return s, err
}
