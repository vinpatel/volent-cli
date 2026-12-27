package main

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

var reCIDR = regexp.MustCompile(`^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}/[0-9]{1,2}$`)

// A volary's node directory holds its disk overlay (disk.qcow2, where the
// vault, the journal, agents and settings live), its pinned base image, its
// UEFI variables, its API token and its port. volent never deletes one except
// through "volent reset", which asks first.
//
// Which node directory the local commands act on, first match wins:
//
//	--dir DIR (any local command)      for that command only
//	VOLENT_NODE_DIR                    the environment (QEMU's helpers get it too)
//	"volent attach DIR"                remembered in <state>/node-dir, so the
//	                                   background link agent and Control's
//	                                   start/stop act on it too
//	<state>/node                       volent's own volary

// nodeDirPointer is the file "volent attach" writes.
func nodeDirPointer(root string) string { return filepath.Join(root, "node-dir") }

// resolveNodeDir picks the node directory (see above).
func resolveNodeDir(root string) string {
	if v := os.Getenv("VOLENT_NODE_DIR"); v != "" {
		return v
	}
	if b, err := os.ReadFile(nodeDirPointer(root)); err == nil {
		if p := strings.TrimSpace(string(b)); p != "" && filepath.IsAbs(p) {
			return p
		}
	}
	return filepath.Join(root, "node")
}

// takeDir removes --dir DIR (or --dir=DIR) from args and returns DIR made
// absolute ("" when not given).
func takeDir(args []string) ([]string, string, error) {
	var rest []string
	dir := ""
	for i := 0; i < len(args); i++ {
		a := args[i]
		switch {
		case a == "--dir":
			if i+1 >= len(args) || args[i+1] == "" {
				return nil, "", errors.New("--dir needs a directory")
			}
			dir = args[i+1]
			i++
		case strings.HasPrefix(a, "--dir="):
			dir = strings.TrimPrefix(a, "--dir=")
			if dir == "" {
				return nil, "", errors.New("--dir needs a directory")
			}
		default:
			rest = append(rest, a)
		}
	}
	if dir != "" {
		abs, err := filepath.Abs(dir)
		if err != nil {
			return nil, "", err
		}
		dir = abs
	}
	return rest, dir, nil
}

// hasVolary: the directory holds a volary's disk (its vault and journal).
func hasVolary(dir string) bool {
	st, err := os.Stat(filepath.Join(dir, "disk.qcow2"))
	return err == nil && st.Mode().IsRegular()
}

// nestedVolary is DIR/node when DIR is not a node directory but holds one
// (a project folder such as volary.sh makes: bin/, img/, node/), else "".
func nestedVolary(dir string) string {
	if n := filepath.Join(dir, "node"); !hasVolary(dir) && hasVolary(n) {
		return n
	}
	return ""
}

// pinnedBase finds the read-only base image a node's overlay sits on.
func pinnedBase(dir string) (path, format string, err error) {
	for _, f := range []string{"raw", "qcow2"} {
		p := filepath.Join(dir, "base."+f)
		if _, err := os.Stat(p); err == nil {
			return p, f, nil
		}
	}
	return "", "", fmt.Errorf("%s has a disk but no pinned base image (base.raw or base.qcow2)", dir)
}

// recordedBaseSHA is the sha256 recorded when the base was pinned after
// verification: base-sha256 (volent) or image-sha256 (the long-running
// volary.sh layout).
func recordedBaseSHA(dir string) string {
	for _, f := range []string{"base-sha256", "image-sha256"} {
		if b, err := os.ReadFile(filepath.Join(dir, f)); err == nil {
			if s := strings.TrimSpace(string(b)); reSHA.MatchString(s) {
				return s
			}
		}
	}
	return ""
}

// checkPinnedBase: a restart boots only a base that still hashes to the sha
// it was verified with. want is a freshly verified signed image's sha ("" to
// use the sha recorded in the node directory). Nothing recorded and nothing
// verified: refused, never trusted on first use.
func checkPinnedBase(dir, want string) (string, error) {
	base, _, err := pinnedBase(dir)
	if err != nil {
		return "", err
	}
	if want == "" {
		want = recordedBaseSHA(dir)
	}
	if want == "" {
		return "", refuse("this volary's pinned base has no recorded sha256, so it cannot be checked.",
			"start it with the signed image it was made from: volent up --image <dir with the .manifest>")
	}
	got, err := sha256File(base)
	if err != nil {
		return "", err
	}
	if got != want {
		return "", refuse("THIS VOLARY'S PINNED BASE DOES NOT MATCH ITS VERIFIED SHA256.", base, "hashes to  "+got, "expected   "+want)
	}
	return got, nil
}

// restartNet is the QEMU user network a restart uses, and whether the
// metadata service is offered on it. volent's own volaries keep the network
// they were made on. A volary made by volary.sh (it leaves "provisioned")
// restarts on 192.88.99.0/24 with no metadata service, exactly as volary.sh
// restarts it. A node file "net" (a CIDR) overrides both.
func restartNet(dir string) (string, bool) {
	if b, err := os.ReadFile(filepath.Join(dir, "net")); err == nil {
		if n := strings.TrimSpace(string(b)); reCIDR.MatchString(n) {
			return n, n == "169.254.169.0/24"
		}
	}
	if _, err := os.Stat(filepath.Join(dir, "provisioned")); err == nil {
		return "192.88.99.0/24", false
	}
	return "169.254.169.0/24", true
}

// --- attach / detach -------------------------------------------------------------

func cmdAttach(args []string) error {
	if len(args) != 1 {
		return errors.New("usage: volent attach <volary node directory>   (volent detach goes back to volent's own)")
	}
	dir, err := filepath.Abs(args[0])
	if err != nil {
		return err
	}
	if !hasVolary(dir) {
		if n := nestedVolary(dir); n != "" {
			return fmt.Errorf("no volary in %s itself; its node directory is %s: volent attach %s", dir, n, n)
		}
		return fmt.Errorf("no volary in %s (it has no disk.qcow2). volent up --dir %s makes a new one there", dir, dir)
	}
	if strings.Contains(dir, ",") {
		return fmt.Errorf("paths with ',' are not supported: %s", dir)
	}
	root := getDirs().Root
	if err := os.MkdirAll(root, 0o700); err != nil {
		return err
	}
	if err := writePrivate(nodeDirPointer(root), dir+"\n"); err != nil {
		return err
	}
	ok("attached %s: up, down, status, logs, agents --local and Control now act on it (nothing in it was changed)", dir)
	if linked() {
		fmt.Printf("  %s\n", dim("Control shows it at the link agent's next report (a few seconds)."))
	}
	return nil
}

func cmdDetach(args []string) error {
	root := getDirs().Root
	b, err := os.ReadFile(nodeDirPointer(root))
	if err != nil {
		ok("not attached; volent acts on its own volary")
		return nil
	}
	os.Remove(nodeDirPointer(root))
	ok("detached %s (left as it was, running or not); volent acts on its own volary again", strings.TrimSpace(string(b)))
	return nil
}

// --- reset: the only way volent deletes a volary --------------------------------

// confirmIn and confirmTTY are variables so tests need no terminal.
var (
	confirmIn  io.Reader = os.Stdin
	confirmTTY           = stdinTerminal
)

func cmdReset(args []string) error {
	yes := false
	for _, a := range args {
		switch a {
		case "--yes":
			yes = true
		case "--local":
		default:
			return fmt.Errorf("reset: unknown option %s", a)
		}
	}
	unlock, err := takeLock()
	if err != nil {
		return err
	}
	defer unlock()
	d := getDirs()
	dir := filepath.Clean(d.Node)
	if _, err := os.Stat(dir); err != nil {
		ok("nothing to reset: %s does not exist", dir)
		return nil
	}
	if err := resetAllowed(dir, d); err != nil {
		return err
	}
	if pid := diskBusyPID(); pid != 0 {
		return fmt.Errorf("the volary in %s is running (pid %d); stop it first: volent down", dir, pid)
	}
	fmt.Println()
	fmt.Printf("  %s\n", bold("This deletes the volary in "+dir))
	fmt.Printf("  %s\n\n", "Its vault (secrets), journal, agents, schedules and settings are gone for good.")
	if confirmTTY() {
		fmt.Printf("  Type %s to delete it: ", bold("delete"))
		line, _ := bufio.NewReader(confirmIn).ReadString('\n')
		if strings.TrimSpace(line) != "delete" {
			return errors.New("not reset; nothing was deleted")
		}
	} else if !yes {
		return errors.New("reset deletes the volary's vault and journal; with no terminal to confirm on, pass --yes")
	}
	if err := os.RemoveAll(dir); err != nil {
		return err
	}
	if b, err := os.ReadFile(nodeDirPointer(d.Root)); err == nil && filepath.Clean(strings.TrimSpace(string(b))) == dir {
		os.Remove(nodeDirPointer(d.Root))
	}
	ok("reset: %s deleted (the verified images are kept); volent up starts a new volary", dir)
	return nil
}

// resetAllowed: only a directory that holds a volary, and never one of the
// places a wrong --dir could point at by mistake.
func resetAllowed(dir string, d dirs) error {
	if err := nodeDirAllowed(dir, d); err != nil {
		return fmt.Errorf("refusing to reset %s: it is not a volary node directory", dir)
	}
	if !hasVolary(dir) {
		if _, err := os.Stat(filepath.Join(dir, "api-token")); err != nil {
			return fmt.Errorf("refusing to reset %s: no volary in it (no disk.qcow2 or api-token)", dir)
		}
	}
	return nil
}

// nodeDirAllowed: never the places a wrong --dir could point at by mistake
// (a new volary is not made there, and reset never deletes one).
func nodeDirAllowed(dir string, d dirs) error {
	home, _ := os.UserHomeDir()
	dir = filepath.Clean(dir)
	// Nor any directory that holds the home, state or images directory.
	for _, keep := range []string{home, d.Root, d.Images} {
		if keep != "" && holds(dir, keep) {
			return fmt.Errorf("refusing to use %s as a volary node directory: it holds %s", dir, keep)
		}
	}
	for _, bad := range []string{"/", home, d.Root, d.Images, filepath.Dir(d.Images)} {
		if bad == "" {
			continue
		}
		if dir == filepath.Clean(bad) {
			return fmt.Errorf("refusing to use %s as a volary node directory; pick a directory of its own, e.g. %s", dir, filepath.Join(d.Root, "node"))
		}
		if real, err := filepath.EvalSymlinks(dir); err == nil {
			if rb, err := filepath.EvalSymlinks(bad); err == nil && real == rb {
				return fmt.Errorf("refusing to use %s (it is %s) as a volary node directory", dir, rb)
			}
		}
	}
	return nil
}

// holds: inner is strictly inside outer, comparing the paths as given and
// with symlinks resolved.
func holds(outer, inner string) bool {
	in := func(o, i string) bool {
		rel, err := filepath.Rel(o, i)
		return err == nil && rel != "." && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
	}
	if in(filepath.Clean(outer), filepath.Clean(inner)) {
		return true
	}
	ro, err1 := filepath.EvalSymlinks(outer)
	ri, err2 := filepath.EvalSymlinks(inner)
	return err1 == nil && err2 == nil && in(ro, ri)
}
