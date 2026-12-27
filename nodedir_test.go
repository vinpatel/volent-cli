package main

import (
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

// isolateState gives the test its own home and state directory.
func isolateState(t *testing.T) dirs {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("XDG_STATE_HOME", filepath.Join(home, "state"))
	t.Setenv("XDG_DATA_HOME", filepath.Join(home, "data"))
	t.Setenv("VOLENT_NODE_DIR", "")
	t.Setenv("VOLENT_IMAGES_DIR", "")
	t.Setenv("NO_COLOR", "1")
	return getDirs()
}

// makeVolary writes a stand-in node directory: a pinned base, the overlay
// that holds the vault and journal, and the run files.
func makeVolary(t *testing.T, dir string, layout string) map[string]string {
	t.Helper()
	os.MkdirAll(dir, 0o700)
	base := []byte("pinned base image bytes")
	sum := sha256.Sum256(base)
	files := map[string]string{
		"base.raw":   string(base),
		"disk.qcow2": "overlay: vault=secret-1 journal=run-1..run-99",
		"api-token":  "tok-kept-across-restarts\n",
		"port":       "1\n", // never free: a restart must pick another and keep the rest
		"vars.fd":    "uefi vars",
		"user-data":  "api_token: tok-kept-across-restarts\napi_bind: 0.0.0.0\n",
	}
	switch layout {
	case "volent":
		files["base-sha256"] = hex.EncodeToString(sum[:]) + "\n"
	case "volary.sh":
		files["image-sha256"] = hex.EncodeToString(sum[:]) + "\n"
		files["provisioned"] = "2026-12-26T00:00:00Z\n"
		files["serial-2.log"] = "boot 2\n"
	}
	for n, c := range files {
		if err := os.WriteFile(filepath.Join(dir, n), []byte(c), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return files
}

func assertKept(t *testing.T, dir string, files map[string]string, except ...string) {
	t.Helper()
	skip := map[string]bool{}
	for _, e := range except {
		skip[e] = true
	}
	for n, want := range files {
		if skip[n] {
			continue
		}
		got, err := os.ReadFile(filepath.Join(dir, n))
		if err != nil {
			t.Fatalf("%s was deleted: %v", n, err)
		}
		if string(got) != want {
			t.Fatalf("%s was rewritten: %q", n, got)
		}
	}
}

type bootCall struct {
	node, cidr string
	imds       bool
	port       int
}

// stubBoot replaces QEMU: up runs every check, then records what it would boot.
func stubBoot(t *testing.T) *[]bootCall {
	t.Helper()
	calls := &[]bootCall{}
	oldBoot, oldHost := bootFn, checkHostFn
	bootFn = func(o upOpts, kit *hostKit, d dirs, port int, cidr string, withIMDS, devKeys bool, done string) error {
		*calls = append(*calls, bootCall{d.Node, cidr, withIMDS, port})
		return nil
	}
	checkHostFn = func() (*hostKit, error) {
		return &hostKit{QEMU: "/nonexistent/qemu", QEMUImg: "/nonexistent/qemu-img"}, nil
	}
	t.Cleanup(func() { bootFn, checkHostFn = oldBoot, oldHost })
	return calls
}

func TestUpRestartsExistingVolaryWithoutDeletingIt(t *testing.T) {
	d := isolateState(t)
	calls := stubBoot(t)
	files := makeVolary(t, d.Node, "volent")
	if err := up(upOpts{noFetch: true, quiet: true}); err != nil {
		t.Fatal(err)
	}
	if len(*calls) != 1 {
		t.Fatalf("boot calls: %v", *calls)
	}
	c := (*calls)[0]
	if c.node != d.Node || c.cidr != "169.254.169.0/24" || !c.imds || c.port <= 1 {
		t.Fatalf("restart booted %+v", c)
	}
	// The vault, journal, token, UEFI vars and base are all as they were;
	// only the taken port was replaced.
	assertKept(t, d.Node, files, "port")
	// Twice more: still nothing deleted.
	for i := 0; i < 2; i++ {
		if err := up(upOpts{noFetch: true, quiet: true}); err != nil {
			t.Fatal(err)
		}
	}
	assertKept(t, d.Node, files, "port")
}

func TestUpRestartsVolaryShLayoutAsVolaryShDoes(t *testing.T) {
	isolateState(t)
	calls := stubBoot(t)
	dir := filepath.Join(t.TempDir(), "volent-aeorank", "node")
	files := makeVolary(t, dir, "volary.sh")
	t.Setenv("VOLENT_NODE_DIR", dir) // what --dir sets
	if err := up(upOpts{noFetch: true, quiet: true}); err != nil {
		t.Fatal(err)
	}
	c := (*calls)[0]
	if c.node != dir || c.cidr != "192.88.99.0/24" || c.imds {
		t.Fatalf("volary.sh volary restarted as %+v; want 192.88.99.0/24 with no metadata service", c)
	}
	assertKept(t, dir, files, "port")
}

func TestUpRefusesTamperedOrUncheckableBaseAndKeepsData(t *testing.T) {
	d := isolateState(t)
	calls := stubBoot(t)
	files := makeVolary(t, d.Node, "volent")
	os.Chmod(filepath.Join(d.Node, "base.raw"), 0o600)
	os.WriteFile(filepath.Join(d.Node, "base.raw"), []byte("swapped base"), 0o600)
	err := up(upOpts{noFetch: true, quiet: true})
	if err == nil || !strings.Contains(err.Error(), "DOES NOT MATCH") {
		t.Fatalf("tampered base: %v", err)
	}
	os.Remove(filepath.Join(d.Node, "base-sha256"))
	err = up(upOpts{noFetch: true, quiet: true})
	if err == nil || !strings.Contains(err.Error(), "no recorded sha256") {
		t.Fatalf("unrecorded base: %v", err)
	}
	if len(*calls) != 0 {
		t.Fatalf("booted an unverified base: %v", *calls)
	}
	assertKept(t, d.Node, files, "base.raw", "base-sha256")
}

func TestDownKeepsVolaryData(t *testing.T) {
	d := isolateState(t)
	files := makeVolary(t, d.Node, "volent")
	os.WriteFile(filepath.Join(d.Node, "qemu.pid"), []byte("999999\n"), 0o600) // stale
	if err := cmdDown(nil); err != nil {
		t.Fatal(err)
	}
	assertKept(t, d.Node, files)
}

func TestResetNeedsConfirmation(t *testing.T) {
	d := isolateState(t)
	files := makeVolary(t, d.Node, "volent")
	oldIn, oldTTY := confirmIn, confirmTTY
	t.Cleanup(func() { confirmIn, confirmTTY = oldIn, oldTTY })

	// No terminal and no --yes: refused.
	confirmTTY = func() bool { return false }
	if err := cmdReset(nil); err == nil || !strings.Contains(err.Error(), "--yes") {
		t.Fatalf("reset without confirmation: %v", err)
	}
	assertKept(t, d.Node, files)

	// A terminal, but the wrong word: refused.
	confirmTTY = func() bool { return true }
	confirmIn = strings.NewReader("yes\n")
	if err := cmdReset(nil); err == nil {
		t.Fatal("reset accepted 'yes' instead of 'delete'")
	}
	assertKept(t, d.Node, files)

	// Typed "delete": gone.
	confirmIn = strings.NewReader("delete\n")
	if err := cmdReset(nil); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(d.Node); !os.IsNotExist(err) {
		t.Fatalf("node still there: %v", err)
	}
}

func TestResetRefusesNonVolaryDirs(t *testing.T) {
	d := isolateState(t)
	oldTTY := confirmTTY
	confirmTTY = func() bool { return false }
	t.Cleanup(func() { confirmTTY = oldTTY })
	home, _ := os.UserHomeDir()
	os.WriteFile(filepath.Join(home, "disk.qcow2"), []byte("x"), 0o600)
	notVolary := t.TempDir()
	os.WriteFile(filepath.Join(notVolary, "notes.txt"), []byte("mine"), 0o600)
	for _, dir := range []string{home, notVolary, d.Root} {
		t.Setenv("VOLENT_NODE_DIR", dir)
		if err := cmdReset([]string{"--yes"}); err == nil || !strings.Contains(err.Error(), "refusing") {
			t.Fatalf("reset %s: %v", dir, err)
		}
	}
	if _, err := os.Stat(filepath.Join(notVolary, "notes.txt")); err != nil {
		t.Fatal("a non-volary directory was deleted")
	}
}

func TestTakeDir(t *testing.T) {
	rest, dir, err := takeDir([]string{"up", "--dir", "rel/node", "--local"})
	if err != nil || dir == "" || !filepath.IsAbs(dir) || !strings.HasSuffix(dir, "rel/node") || strings.Join(rest, " ") != "up --local" {
		t.Fatalf("%v %q %v", rest, dir, err)
	}
	if _, dir, _ = takeDir([]string{"--dir=/x/node"}); dir != "/x/node" {
		t.Fatalf("--dir=: %q", dir)
	}
	if _, _, err = takeDir([]string{"--dir"}); err == nil {
		t.Fatal("--dir with no value accepted")
	}
}

// A volary made by another tool, running: attach makes every local command,
// the link agent's report and Control's API jobs act on it, and reset refuses
// while it runs. Detach leaves it alone.
func TestAttachExistingRunningVolary(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("uses /bin/sh as the stand-in QEMU")
	}
	d := isolateState(t)
	other := filepath.Join(t.TempDir(), "volent-aeorank", "node")
	files := makeVolary(t, other, "volary.sh")

	if err := cmdAttach([]string{t.TempDir()}); err == nil {
		t.Fatal("attached a directory with no volary")
	}

	// The volary's API, and a process whose command line names its disk (as QEMU's does).
	var seen []string
	srv := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer tok-kept-across-restarts" {
			rw.WriteHeader(401)
			return
		}
		seen = append(seen, r.Method+" "+r.URL.Path)
		switch r.URL.Path {
		case "/v1/system/health":
			rw.Write([]byte(`{"status":"ok","agents":2,"uptime_ms":1000}`))
		default:
			rw.Write([]byte(`{"items":[]}`))
		}
	}))
	defer srv.Close()
	u, _ := url.Parse(srv.URL)
	os.WriteFile(filepath.Join(other, "port"), []byte(u.Port()+"\n"), 0o600)
	files["port"] = u.Port() + "\n"
	proc := exec.Command("/bin/sh", "-c", "sleep 30; :", filepath.Join(other, "disk.qcow2"))
	if err := proc.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() { proc.Process.Kill(); proc.Wait() }()
	os.WriteFile(filepath.Join(other, "qemu.pid"), []byte(strconv.Itoa(proc.Process.Pid)+"\n"), 0o600)
	time.Sleep(50 * time.Millisecond)

	if err := cmdAttach([]string{other}); err != nil {
		t.Fatal(err)
	}
	if got := getDirs().Node; got != other {
		t.Fatalf("node dir after attach: %s", got)
	}
	if r := agentReport(); r.State != "running" || r.Agents == nil || *r.Agents != 2 {
		t.Fatalf("Control would see %+v", r)
	}
	res := runJob(job{Kind: "api", Method: "GET", Path: "/v1/agents"})
	if res["status"] != 200 {
		t.Fatalf("Control's API job: %v", res)
	}
	if len(seen) == 0 || seen[len(seen)-1] != "GET /v1/agents" {
		t.Fatalf("the attached volary saw %v", seen)
	}
	if err := cmdReset([]string{"--yes"}); err == nil || !strings.Contains(err.Error(), "running") {
		t.Fatalf("reset of a running volary: %v", err)
	}
	if err := cmdDetach(nil); err != nil {
		t.Fatal(err)
	}
	if got := getDirs().Node; got != filepath.Join(d.Root, "node") {
		t.Fatalf("node dir after detach: %s", got)
	}
	assertKept(t, other, files)
}

// startFakeQEMU runs a process whose command line names diskArg, and records
// its pid in dir/qemu.pid, as a launcher would.
func startFakeQEMU(t *testing.T, dir, diskArg string) {
	t.Helper()
	proc := exec.Command("/bin/sh", "-c", "sleep 30; :", diskArg)
	if err := proc.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { proc.Process.Kill(); proc.Wait() })
	os.WriteFile(filepath.Join(dir, "qemu.pid"), []byte(strconv.Itoa(proc.Process.Pid)+"\n"), 0o600)
	time.Sleep(50 * time.Millisecond)
}

// A launcher that wrote the disk path another way (relative, or through a
// symlink) is still running it: reset must not delete it and up must not boot
// the same disk a second time.
func TestRunningUnderAnotherPathSpellingIsNotDeletedOrBootedTwice(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("uses /bin/sh as the stand-in QEMU")
	}
	d := isolateState(t)
	calls := stubBoot(t)
	files := makeVolary(t, d.Node, "volary.sh")
	startFakeQEMU(t, d.Node, "node/disk.qcow2")
	oldTTY := confirmTTY
	confirmTTY = func() bool { return false }
	t.Cleanup(func() { confirmTTY = oldTTY })
	if err := cmdReset([]string{"--yes"}); err == nil || !strings.Contains(err.Error(), "running") {
		t.Fatalf("reset while running under another spelling: %v", err)
	}
	if err := up(upOpts{noFetch: true, quiet: true}); err == nil || !strings.Contains(err.Error(), "twice") {
		t.Fatalf("up booted a disk that is still running: %v", err)
	}
	if len(*calls) != 0 {
		t.Fatalf("boot calls: %v", *calls)
	}
	assertKept(t, d.Node, files)
}

// Attached through a symlink, a running volary still shows as running.
func TestAttachThroughSymlinkSeesRunningVolary(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("uses /bin/sh as the stand-in QEMU")
	}
	isolateState(t)
	base := t.TempDir()
	real := filepath.Join(base, "real-node")
	makeVolary(t, real, "volary.sh")
	realResolved, _ := filepath.EvalSymlinks(real)
	link := filepath.Join(base, "link-node")
	if err := os.Symlink(real, link); err != nil {
		t.Fatal(err)
	}
	startFakeQEMU(t, real, filepath.Join(realResolved, "disk.qcow2"))
	if err := cmdAttach([]string{link}); err != nil {
		t.Fatal(err)
	}
	if pid := nodePID(); pid == 0 {
		t.Fatal("a volary attached through a symlink shows as stopped")
	}
}

// up never makes a new volary in the home, state or images directory.
func TestUpRefusesToMakeAVolaryInHome(t *testing.T) {
	d := isolateState(t)
	stubBoot(t)
	home, _ := os.UserHomeDir()
	for _, dir := range []string{home, d.Root} {
		t.Setenv("VOLENT_NODE_DIR", dir)
		err := up(upOpts{noFetch: true, quiet: true})
		if err == nil || !strings.Contains(err.Error(), "refusing") {
			t.Fatalf("up in %s: %v", dir, err)
		}
	}
}
