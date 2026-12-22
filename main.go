// volent runs a VOLENT volary on this machine, as you, and links it to your
// free account at app.volent.dev. It is the same program on macOS, Windows and
// Linux; only the hypervisor underneath changes.
package main

import (
	"fmt"
	"os"
	"strings"
)

const usageText = `volent: run a VOLENT volary on this machine, managed from any browser.

  volent setup                 first run: fetch the image, start it, link your account
  volent up                    verify the signed image and start the volary
  volent down                  stop it and throw its scratch disk away
  volent status                is it running, and what it says
  volent logs [-n N]           the volary's console log
  volent fetch                 download the public preview image
  volent verify                verify the image only; start nothing
  volent link                  see and control it from your free account
  volent unlink                stop connecting this machine to your account
  volent version

Free on your own machine. Want it on even when this computer is off? We can
host it for you: https://app.volent.dev/billing
`

var version = "0.1.0-dev"

func main() {
	args := os.Args[1:]
	if len(args) == 0 {
		fmt.Print(usageText)
		return
	}
	cmd, rest := args[0], args[1:]
	var err error
	switch cmd {
	case "setup":
		err = cmdSetup(rest)
	case "up":
		err = cmdUp(rest)
	case "down":
		err = cmdDown(rest)
	case "status":
		err = cmdStatus(rest)
	case "logs":
		err = cmdLogs(rest)
	case "fetch":
		err = cmdFetch(rest)
	case "verify":
		err = cmdVerify(rest)
	case "link":
		err = cmdLink(rest)
	case "unlink":
		err = cmdUnlink(rest)
	case "agent":
		err = cmdAgent(rest)
	case "version", "--version", "-v":
		fmt.Printf("volent %s\n", version)
	case "help", "--help", "-h":
		fmt.Print(usageText)
	// Internal: run by QEMU or by volent itself, never by a person.
	case "_imds":
		err = runIMDS()
	case "_logkeeper":
		err = runLogKeeper(rest)
	case "_make-slim":
		err = cmdMakeSlim(rest)
	default:
		err = fmt.Errorf("unknown command %q (try: volent help)", cmd)
	}
	if err != nil {
		msg := err.Error()
		if !strings.HasPrefix(msg, "volent:") {
			msg = "volent: " + msg
		}
		fmt.Fprintln(os.Stderr, msg)
		os.Exit(1)
	}
}

func say(format string, a ...any) { fmt.Printf("volent: "+format+"\n", a...) }
