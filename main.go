// volent steers your VOLENT volaries from a terminal: sign in, send agents,
// approve what they ask, check their signed records. The volaries are hosted
// by VOLENT. The older way, running a volary on this machine under QEMU,
// stays available as the legacy commands (volent help --local).
package main

import (
	"fmt"
	"os"
	"strings"
)

const usageText = `volent: run AI agents in a sealed volary, hosted by VOLENT.

  volent login                  sign in (free): opens your browser, no setup
  volent logout                 sign out on this computer
  volent status [--json]        your account, your volaries, approvals waiting
  volent use <volary>           pick the volary the other commands act on

  volent agent apply <agent.json> [--replace]
  volent agent ls | run <name> [--input TEXT] | stop <name> | start <name> | rm <name>
  volent run logs <agent> [-n N]      what an agent did, step by step
  volent approvals                    what is waiting for your OK
  volent approve <agent>              approve exactly what was shown
  volent deny <agent>
  volent record get [-o FILE]         fetch a fresh signed record, check it here
  volent record verify FILE           check a saved record's signature
  volent model show | set <provider> <model>   the key is asked for, never shown
  volent volary start | stop
  volent version

  Add --volary NAME to any command to pick a volary for that command only.
  Add --local to send agents to the volary on this computer: free, no sign-in.

Legacy: run the volary on this computer (--local): volent help --local
`

const localUsageText = `Legacy: run the volary on this computer (needs QEMU; no sign-in needed)

  volent setup --local         first run: fetch the image, start it, offer to link
  volent up --local            fetch the signed image if needed, verify it, start the volary
                               (a volary already there starts again on its own disk)
  volent down                  stop it; its disk (vault, journal) is kept
  volent reset                 delete the volary and its data (asks you to type "delete")
  volent attach <dir>          act on an existing volary's node directory, e.g. one
                               made by another tool; Control then shows and steers it
  volent detach                go back to volent's own volary (leaves <dir> as it is)
  --dir <dir>                  any local command, on that node directory only
  volent status --local        is it running, and what it says
  volent logs [-n N]           the volary's console log
  volent fetch                 get the current signed image through your account service
  volent verify                verify the image only; start nothing
  volent agent apply|ls|run|rm ... --local   agents on it, with its own token
  volent run logs <agent> --local            what one of them did
  volent link                  see and control it from your free account
  volent unlink                stop connecting this machine to your account
  volent link-agent            the background connection link starts (not for typing)

  "volent local <command>" works too, e.g. volent local up.
`

var version = "0.2.1"

func main() {
	args := os.Args[1:]
	if len(args) == 0 {
		fmt.Print(usageText)
		return
	}
	cmd, rest := args[0], args[1:]
	if cmd == "local" && len(rest) > 0 { // volent local up == volent up --local
		cmd, rest = rest[0], append(rest[1:], "--local")
		if cmd == "logs" || cmd == "down" || cmd == "fetch" || cmd == "verify" || cmd == "link" || cmd == "unlink" || cmd == "attach" || cmd == "detach" {
			rest = rest[:len(rest)-1]
		}
	}
	// --dir DIR: the volary node directory the local commands act on, for
	// this command only (QEMU's helpers inherit it through the environment).
	rest, dir, err := takeDir(rest)
	if err == nil && dir != "" {
		os.Setenv("VOLENT_NODE_DIR", dir)
		rest = dirImpliesLocal(cmd, rest)
	}
	switch {
	case err != nil:
	default:
		err = dispatch(cmd, rest)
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

func dispatch(cmd string, rest []string) error {
	var err error
	switch cmd {
	case "setup":
		err = cmdSetup(rest)
	case "up":
		err = cmdUp(rest)
	case "down":
		err = cmdDown(rest)
	case "login":
		err = cmdLogin(rest)
	case "logout":
		err = cmdLogout(rest)
	case "status":
		err = cmdHostedStatus(rest)
	case "use":
		err = cmdUse(rest)
	case "agent":
		// With no words after it and no terminal, this is the login item that
		// "volent link" installed in 0.1 (it runs "volent agent"): keep it working.
		if len(rest) == 0 && !stdinTerminal() {
			err = cmdAgent(rest)
		} else {
			err = cmdHostedAgent(rest)
		}
	case "link-agent":
		err = cmdAgent(rest)
	case "run":
		err = cmdRun(rest)
	case "approvals":
		err = cmdApprovals(rest)
	case "approve":
		err = cmdDecide("approved", rest)
	case "deny":
		err = cmdDecide("rejected", rest)
	case "record":
		err = cmdRecord(rest)
	case "model":
		err = cmdModel(rest)
	case "volary":
		err = cmdVolary(rest)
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
	case "attach":
		err = cmdAttach(rest)
	case "detach":
		err = cmdDetach(rest)
	case "reset":
		err = cmdReset(rest)
	case "version", "--version", "-v":
		fmt.Printf("volent %s\n", version)
	case "help", "--help", "-h":
		if len(rest) > 0 && (rest[0] == "--local" || rest[0] == "local") {
			fmt.Print(localUsageText)
		} else {
			fmt.Print(usageText)
		}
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
	return err
}

// dirImpliesLocal: --dir names a volary on this computer, so the commands
// that otherwise go to the account (status, agent, run) act on it.
func dirImpliesLocal(cmd string, rest []string) []string {
	switch cmd {
	case "status", "agent", "run":
		for _, a := range rest {
			if a == "--local" {
				return rest
			}
		}
		return append(rest, "--local")
	}
	return rest
}

// stdinTerminal: someone can type an answer (not /dev/null, a pipe or a
// file, as under cron, systemd, launchd or CI).
func stdinTerminal() bool { return isTerminal(os.Stdin) }

func say(format string, a ...any) { fmt.Printf("volent: "+format+"\n", a...) }
