package main

import (
	"errors"
	"fmt"
	"os"
	"strings"
)

// The volary on this computer ("volent up --local") is free and needs no
// account: the agent commands reach it on 127.0.0.1 with the API token that
// "volent up" made for it (node/api-token), exactly as "volent status --local"
// does. Nothing here reads, asks for or sends an account sign-in.

// localVolary is the name the volary on this computer answers to:
// --volary local, or "volent use local".
const localVolary = "local"

// localRunning reports whether a volary runs on this computer (a variable so
// tests need no QEMU).
var localRunning = func() bool { return nodePID() != 0 }

// errNoLocal is said when the local volary was asked for and none runs.
var errNoLocal = errors.New("no volary runs on this computer. Start one, free and with no account: volent up --local")

// takeLocal removes --local from args.
func takeLocal(args []string) ([]string, bool) {
	var rest []string
	found := false
	for _, a := range args {
		if a == "--local" {
			found = true
			continue
		}
		rest = append(rest, a)
	}
	return rest, found
}

// wantsLocal decides, WITHOUT touching the account, whether a command is for
// the local volary: asked for by name or flag, picked with "volent use local",
// or (nothing picked) a local volary runs and no hosted volary was named.
// The caller still sends hosted commands to the account when signed in and
// nothing local was asked for; see target.
func wantsLocal(flag string, localFlag bool) bool {
	if localFlag || flag == localVolary {
		return true
	}
	return flag == "" && readCfg("volary") == localVolary
}

// signedIn says whether a sign-in token file exists, without reading it.
func signedIn() bool {
	_, err := os.Stat(cfgFile("token"))
	return err == nil
}

// newLocalClient talks to the volary on this computer with its own token.
func newLocalClient() (*client, error) {
	if !localRunning() {
		return nil, errNoLocal
	}
	port := nodePort()
	tok, err := os.ReadFile(nodeFile("api-token"))
	if port <= 0 || err != nil || strings.TrimSpace(string(tok)) == "" {
		return nil, errors.New("the volary on this computer has no API port or token; restart it: volent down && volent up --local")
	}
	return &client{base: fmt.Sprintf("http://127.0.0.1:%d", port), token: strings.TrimSpace(string(tok)), local: true}, nil
}

// errLocalOnlyHosted is said for what only a hosted volary does today.
func errLocalOnlyHosted(what string) error {
	return fmt.Errorf("%s is not on the volary on this computer; it needs a hosted volary (volent login)", what)
}

// localPath turns a hosted path (/api/v1/volaries/<v>/...) into the local
// volary's own API path, or says the local volary cannot do it.
func localPath(method, p string) (string, error) {
	prefix := vpath(localVolary, "")
	if !strings.HasPrefix(p, prefix) {
		return "", errLocalOnlyHosted("that")
	}
	rest, query := strings.TrimPrefix(p, prefix), ""
	if i := strings.IndexByte(rest, '?'); i >= 0 {
		rest, query = rest[:i], rest[i:]
	}
	parts := strings.Split(strings.TrimPrefix(rest, "/"), "/")
	switch {
	case rest == "/agents" && (method == "GET" || method == "POST"):
		return "/v1/agents", nil // ?replace=true is handled by the caller (delete, then create)
	case len(parts) == 2 && parts[0] == "agents" && method == "DELETE":
		return "/v1/agents/" + parts[1], nil
	case len(parts) == 3 && parts[0] == "agents" && parts[2] == "run" && method == "POST":
		return "/v1/agents/" + parts[1] + "/trigger", nil
	case len(parts) == 3 && parts[0] == "agents" && parts[2] == "journal" && method == "GET":
		return "/v1/agents/" + parts[1] + "/journal" + query, nil
	case len(parts) == 3 && parts[0] == "agents" && (parts[2] == "stop" || parts[2] == "start"):
		return "", errLocalOnlyHosted("agent " + parts[2] + " (keeping a stopped agent's definition)")
	case len(parts) >= 1 && parts[0] == "approvals":
		return "", errLocalOnlyHosted("the approvals list")
	case len(parts) >= 1 && parts[0] == "model":
		return "", errLocalOnlyHosted("model show|set")
	case len(parts) >= 1 && parts[0] == "record":
		return "", errLocalOnlyHosted("record get")
	case rest == "/start" || rest == "/stop":
		return "", errors.New("the volary on this computer starts with volent up --local and stops with volent down")
	}
	return "", errLocalOnlyHosted("that")
}
