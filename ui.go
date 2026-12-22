package main

import (
	"fmt"
	"os"
	"strings"
)

// The VOLENT look in a terminal: black and white, and colour only where it
// carries meaning (site/DESIGN.md): teal = verified or works, orange = blocked
// or failed, amber = waiting. Colour only on a terminal, never with NO_COLOR.

var colour = func() bool {
	if os.Getenv("NO_COLOR") != "" || os.Getenv("TERM") == "dumb" {
		return false
	}
	fi, err := os.Stdout.Stat()
	return err == nil && fi.Mode()&os.ModeCharDevice != 0
}()

func rgb(r, g, b int, s string) string {
	if !colour {
		return s
	}
	return fmt.Sprintf("\x1b[38;2;%d;%d;%dm%s\x1b[0m", r, g, b, s)
}

func bold(s string) string {
	if !colour {
		return s
	}
	return "\x1b[1m" + s + "\x1b[0m"
}

func dim(s string) string   { return rgb(0xA1, 0xA1, 0xA1, s) }
func teal(s string) string  { return rgb(0x3D, 0xDC, 0xC4, s) }
func amber(s string) string { return rgb(0xF2, 0xB1, 0x38, s) }
func orange(s string) string {
	return rgb(0xF2, 0x80, 0x3B, s)
}

// The wordmark, shown once at the top of setup and up.
func banner(sub string) {
	fmt.Println()
	fmt.Printf("  %s  %s\n", bold("V O L E N T"), dim(sub))
	fmt.Println()
}

func ok(format string, a ...any)   { fmt.Printf("  %s %s\n", teal("✓"), fmt.Sprintf(format, a...)) }
func step(format string, a ...any) { fmt.Printf("  %s %s\n", dim("›"), fmt.Sprintf(format, a...)) }
func wait(format string, a ...any) { fmt.Printf("  %s %s\n", amber("…"), fmt.Sprintf(format, a...)) }
func warn(format string, a ...any) { fmt.Printf("  %s %s\n", amber("!"), fmt.Sprintf(format, a...)) }

// refusal is what verification returns when something does not check out:
// shown loud, in the blocked colour, never softened.
type refusal struct{ lines []string }

func refuse(lines ...string) error { return &refusal{lines} }

func (r *refusal) Error() string {
	var b strings.Builder
	b.WriteString(orange("✗ REFUSED: " + r.lines[0]))
	for _, l := range r.lines[1:] {
		b.WriteString("\n    " + l)
	}
	return "volent: " + b.String()
}

// A key-value block, aligned, for status and "it is up" summaries.
func table(rows [][2]string) {
	w := 0
	for _, r := range rows {
		if len(r[0]) > w {
			w = len(r[0])
		}
	}
	for _, r := range rows {
		fmt.Printf("  %s  %s\n", dim(fmt.Sprintf("%-*s", w, r[0])), r[1])
	}
}
