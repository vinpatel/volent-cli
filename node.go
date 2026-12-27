package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

const guestAPIPort = 8080 // where the volary's control API listens inside the guest

// --- finding QEMU and UEFI firmware -----------------------------------------

type hostKit struct {
	QEMU, QEMUImg string
	Code, Vars    string // Vars may be "": then a blank store of the right size is made
	Accel, CPU    string
	AccelNote     string
}

func exeDir() string {
	exe, err := os.Executable()
	if err != nil {
		return ""
	}
	if r, err := filepath.EvalSymlinks(exe); err == nil {
		exe = r
	}
	return filepath.Dir(exe)
}

func findQEMU() (string, string, error) {
	name := "qemu-system-x86_64"
	img := "qemu-img"
	if runtime.GOOS == "windows" {
		name, img = name+".exe", img+".exe"
	}
	var cands []string
	if v := os.Getenv("VOLENT_QEMU"); v != "" {
		cands = append(cands, v)
	}
	// A QEMU shipped with volent sits next to it.
	cands = append(cands,
		filepath.Join(exeDir(), "qemu", name),
		filepath.Join(exeDir(), "..", "libexec", "volent", "qemu", name))
	if p, err := exec.LookPath(name); err == nil {
		cands = append(cands, p)
	}
	switch runtime.GOOS {
	case "darwin":
		cands = append(cands, "/opt/homebrew/bin/"+name, "/usr/local/bin/"+name)
	case "windows":
		cands = append(cands, `C:\Program Files\qemu\`+name)
	}
	for _, c := range cands {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			i := filepath.Join(filepath.Dir(c), img)
			if _, err := os.Stat(i); err != nil {
				if p, err := exec.LookPath(img); err == nil {
					i = p
				} else {
					continue
				}
			}
			return c, i, nil
		}
	}
	return "", "", errors.New("QEMU is not installed")
}

// fwSysRoot is where the system firmware paths below are looked up (tests
// point it at a fake tree).
var fwSysRoot = "/"

func findFirmware(qemu string) (code, vars string, err error) {
	qd := filepath.Dir(qemu)
	type pair struct{ code, vars string }
	var cands []pair
	for _, d := range []string{
		filepath.Join(qd, "..", "share", "qemu"), // Homebrew, a bundled QEMU
		filepath.Join(qd, "share"),               // QEMU for Windows
		filepath.Join(exeDir(), "qemu", "share"),
	} {
		cands = append(cands, pair{filepath.Join(d, "edk2-x86_64-code.fd"), filepath.Join(d, "edk2-i386-vars.fd")})
	}
	sys := func(p string) string { return filepath.Join(fwSysRoot, p) }
	// Arch, Fedora, openSUSE: OVMF_CODE.4m.fd; Debian 12+/Ubuntu 22.04+
	// (package ovmf): OVMF_CODE_4M.fd with its OVMF_VARS_4M.fd pair.
	for _, d := range []string{"/usr/share/edk2/x64", "/usr/share/edk2-ovmf/x64", "/usr/share/OVMF", "/usr/share/ovmf"} {
		cands = append(cands,
			pair{sys(d + "/OVMF_CODE.4m.fd"), sys(d + "/OVMF_VARS.4m.fd")},
			pair{sys(d + "/OVMF_CODE_4M.fd"), sys(d + "/OVMF_VARS_4M.fd")},
			pair{sys(d + "/OVMF_CODE.fd"), sys(d + "/OVMF_VARS.fd")})
	}
	cands = append(cands, pair{sys("/usr/share/qemu/edk2-x86_64-code.fd"), sys("/usr/share/qemu/edk2-i386-vars.fd")})
	for _, c := range cands {
		if _, err := os.Stat(c.code); err != nil {
			continue
		}
		if _, err := os.Stat(c.vars); err != nil {
			c.vars = "" // QEMU's own firmware: a blank store is made to match it
		}
		return c.code, c.vars, nil
	}
	return "", "", errors.New("no UEFI firmware for x86_64 found")
}

// pickAccel chooses the fastest way this machine can run an x86_64 volary:
// the hardware hypervisor where the CPU is x86_64, emulation where it is not.
func pickAccel() (accel, cpu, note string) {
	if v := os.Getenv("VOLENT_ACCEL"); v != "" {
		return v, envOr("VOLENT_CPU", "max"), "as asked (VOLENT_ACCEL)"
	}
	if runtime.GOARCH != "amd64" {
		return "tcg,thread=multi", "max", "emulated: this " + runtime.GOARCH + " CPU cannot run x86_64 natively; slower, works the same"
	}
	switch runtime.GOOS {
	case "linux":
		if f, err := os.OpenFile("/dev/kvm", os.O_RDWR, 0); err == nil {
			f.Close()
			return "kvm", "host", "KVM"
		}
		return "tcg,thread=multi", "max", "emulated: /dev/kvm is not usable by you (add yourself to the kvm group for full speed)"
	case "darwin":
		return "hvf", "host", "Hypervisor.framework"
	case "windows":
		return "whpx,kernel-irqchip=off", "max", "Windows Hypervisor Platform"
	}
	return "tcg,thread=multi", "max", "emulated"
}

func checkHost() (*hostKit, error) {
	q, qi, err := findQEMU()
	if err != nil {
		return nil, fmt.Errorf("%v.\n  %s", err, installHint())
	}
	code, vars, err := findFirmware(q)
	if err != nil {
		return nil, fmt.Errorf("%v.\n  %s", err, installHint())
	}
	k := &hostKit{QEMU: q, QEMUImg: qi, Code: code, Vars: vars}
	k.Accel, k.CPU, k.AccelNote = pickAccel()
	return k, nil
}

func installHint() string {
	switch runtime.GOOS {
	case "darwin":
		return "Reinstall with the one-line installer from https://volent.dev/install, or: brew install qemu"
	case "windows":
		return "Reinstall with the one-line installer from https://volent.dev/install"
	}
	return "Install your distribution's QEMU (x86_64 system emulator) and OVMF/edk2 UEFI firmware packages."
}

// --- state of the one running volary ------------------------------------------

func nodeFile(name string) string { return filepath.Join(getDirs().Node, name) }

// nodePID is the running volary's QEMU pid, or 0. The pid must still be a
// QEMU that runs THIS node's disk, so a reused pid is never mistaken for it.
func nodePID() int {
	b, err := os.ReadFile(nodeFile("qemu.pid"))
	if err != nil {
		return 0
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(b)))
	if err != nil || pid <= 1 {
		return 0
	}
	if procRunsDisk(procCommandFn(pid), nodeFile("disk.qcow2")) {
		return pid
	}
	return 0
}

// procCommandFn is procCommand; a variable so tests need no real process.
var procCommandFn = procCommand

// diskPathsIn lists every absolute path ending in disk.qcow2 that cmd could
// be naming: each start is a '/' after a space, '=', ',' or the beginning
// (QEMU splits -drive on ',', so a path never holds one; it may hold spaces).
func diskPathsIn(cmd string) []string {
	var out []string
	const name = "disk.qcow2"
	for off := 0; ; {
		i := strings.Index(cmd[off:], name)
		if i < 0 {
			return out
		}
		end := off + i + len(name)
		for st := end - len(name); st >= 0 && cmd[st] != ','; st-- {
			if cmd[st] == '/' && (st == 0 || strings.ContainsRune(" \t=,", rune(cmd[st-1]))) {
				out = append(out, cmd[st:end])
			}
		}
		off = end
	}
}

// procRunsDisk: the command line cmd opens disk, under any spelling of its
// path: the same string, or another absolute path (through a symlink, "..",
// a bind mount) to the very same file.
func procRunsDisk(cmd, disk string) bool {
	if cmd == "" {
		return false
	}
	if strings.Contains(cmd, disk) {
		return true
	}
	want, err := os.Stat(disk)
	if err != nil {
		return false
	}
	for _, p := range diskPathsIn(cmd) {
		if st, err := os.Stat(p); err == nil && os.SameFile(st, want) {
			return true
		}
	}
	return false
}

// diskBusyPID is a looser check than nodePID, for the commands that must not
// act on a disk something may still be running on (reset, a restart): the pid
// in qemu.pid is alive and its command line names a disk.qcow2, under
// whatever spelling of the path its launcher used. 0 when none.
func diskBusyPID() int {
	if pid := nodePID(); pid != 0 {
		return pid
	}
	b, err := os.ReadFile(nodeFile("qemu.pid"))
	if err != nil {
		return 0
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(b)))
	if err != nil || pid <= 1 {
		return 0
	}
	if procMatches(pid, "disk.qcow2") {
		return pid
	}
	return 0
}

func nodePort() int {
	b, _ := os.ReadFile(nodeFile("port"))
	p, _ := strconv.Atoi(strings.TrimSpace(string(b)))
	return p
}

const healthMax = 64 << 10

// health asks the volary for /v1/system/health; returns the HTTP status and
// at most 64 KiB of body (the answer comes from the guest, so it is capped).
func health(port int) (int, []byte) {
	auth, err := os.ReadFile(nodeFile("api-token"))
	if err != nil {
		return 0, nil
	}
	req, _ := http.NewRequest("GET", fmt.Sprintf("http://127.0.0.1:%d/v1/system/health", port), nil)
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(auth)))
	c := &http.Client{Timeout: 5 * time.Second}
	resp, err := c.Do(req)
	if err != nil {
		return 0, nil
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(io.LimitReader(resp.Body, healthMax))
	return resp.StatusCode, b
}

func randHex(n int) string {
	b := make([]byte, n)
	rand.Read(b)
	return hex.EncodeToString(b)
}

func freePort() (int, error) {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return 0, err
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port, nil
}

// --- up -------------------------------------------------------------------

type upOpts struct {
	image   string
	noFetch bool
	quiet   bool
}

func cmdUp(args []string) error {
	o := upOpts{noFetch: os.Getenv("VOLENT_NO_FETCH") != ""}
	for i := 0; i < len(args); i++ {
		switch args[i] {
		case "--image":
			if i+1 >= len(args) {
				return errors.New("--image needs a path")
			}
			o.image = args[i+1]
			i++
		case "--local": // the legacy local volary is what "up" runs
		default:
			return fmt.Errorf("up: unknown option %s", args[i])
		}
	}
	return up(o)
}

func up(o upOpts) error {
	unlock, err := takeLock()
	if err != nil {
		return err
	}
	defer unlock()
	if pid := nodePID(); pid != 0 {
		ok("already running (pid %d) -- volent status", pid)
		return nil
	}
	if !o.quiet {
		banner("your machine · your agents · managed from any browser")
	}
	kit, err := checkHostFn() // before a download this machine could not boot
	if err != nil {
		return err
	}
	d := getDirs()
	// QEMU splits -netdev and -drive on ','.
	if strings.Contains(d.Node, ",") {
		return fmt.Errorf("paths with ',' are not supported: %s", d.Node)
	}
	// A volary is already here: boot its own disk again. Its vault, journal,
	// agents and settings are never deleted by up (only volent reset does).
	if hasVolary(d.Node) {
		if pid := diskBusyPID(); pid != 0 {
			return fmt.Errorf("pid %d (from %s) is still running a volary disk; volent will not boot the same disk twice. Stop it with the tool that started it, or volent down", pid, nodeFile("qemu.pid"))
		}
		return restart(o, kit, d)
	}
	// A new volary is made only in a directory of its own, never next to
	// another volary's node directory (a likely wrong --dir).
	if n := nestedVolary(d.Node); n != "" {
		return fmt.Errorf("%s holds a volary in %s; to start that one: volent up --dir %s (no new volary was made)", d.Node, n, n)
	}
	if err := nodeDirAllowed(d.Node, d); err != nil {
		return err
	}
	img, err := verifiedImage(o, d)
	if err != nil {
		return err
	}
	stopLogKeeper()
	if err := os.MkdirAll(d.Node, 0o700); err != nil {
		return err
	}
	os.Chmod(d.Node, 0o700)

	// QEMU must read exactly the bytes that were verified, so the disk is
	// pinned into this node's private directory (a clone where the filesystem
	// can), made read-only, and checked again. Changing the original
	// afterwards changes nothing here. The pinned disk is never written: the
	// volary runs on an overlay (disk.qcow2), which is its own, kept data.
	wait("pinning the verified disk for this volary...")
	for _, f := range []string{"base.raw", "base.qcow2", "base-sha256"} {
		os.Remove(nodeFile(f)) // a half-made node's leftovers; there is no disk.qcow2 yet
	}
	base := nodeFile("base." + img.Format)
	if err := cloneFile(img.Disk, base); err != nil {
		return err
	}
	os.Chmod(base, 0o400)
	if got, err := sha256File(base); err != nil || got != img.SHA {
		return refuse("the disk changed while it was being copied.", "verified "+img.SHA, "copied   "+got)
	}
	os.WriteFile(nodeFile("base-sha256"), []byte(img.SHA+"\n"), 0o600)
	os.WriteFile(nodeFile("image"), []byte(img.Disk+"\n"), 0o600)
	os.WriteFile(nodeFile("image-label"), []byte(img.M.F("version")+"\n"), 0o600)
	vars := nodeFile("vars.fd")
	if kit.Vars != "" {
		if err := copyFile(kit.Vars, vars); err != nil {
			return err
		}
	} else if err := blankVars(kit.Code, vars); err != nil {
		return err
	}
	// The overlay last: its presence is what marks a volary as made.
	if out, err := exec.Command(kit.QEMUImg, "create", "-q", "-f", "qcow2", "-F", img.Format, "-b", base, nodeFile("disk.qcow2")).CombinedOutput(); err != nil {
		return fmt.Errorf("qemu-img: %v: %s", err, out)
	}

	// The API credential. The volary learns it the way it would in a cloud: as
	// user-data from the metadata service (IMDSv2), served by this program for
	// 169.254.169.254:80 inside QEMU's private network, on its first boot. It
	// keeps it on its own disk, so a restart keeps this token.
	token := randHex(32)
	os.WriteFile(nodeFile("user-data"), []byte("api_token: "+token+"\napi_bind: 0.0.0.0\n"), 0o600)
	os.WriteFile(nodeFile("api-token"), []byte(token+"\n"), 0o600)
	os.WriteFile(nodeFile("imds-session"), []byte(randHex(24)+"\n"), 0o600)

	port, err := freePort()
	if err != nil {
		return err
	}
	os.WriteFile(nodeFile("port"), []byte(strconv.Itoa(port)+"\n"), 0o600)
	return bootFn(o, kit, d, port, "169.254.169.0/24", true, img.DevKeys(), "VOLENT is up")
}

// verifiedImage finds (or fetches) the signed image and verifies it.
func verifiedImage(o upOpts, d dirs) (*image, error) {
	where := d.Images
	if o.image != "" {
		where = o.image
	}
	man, err := findManifest(where)
	if err != nil {
		if o.image != "" || o.noFetch {
			return nil, fmt.Errorf("no VOLENT image at %s (volent fetch gets the current one)", where)
		}
		wait("no image here yet; fetching it (about 65 MB, verified before use)")
		if man, err = fetchImage(); err != nil {
			return nil, err
		}
	}
	return verifyImage(man)
}

// restart boots an existing volary on its own disk. Nothing in its node
// directory is deleted or rewritten except the port (when the old one is
// taken) and the run files (pid, console log). Its pinned base must still
// hash to the sha it was verified with; with --image, to that signed image.
func restart(o upOpts, kit *hostKit, d dirs) error {
	want, devKeys := "", false
	if o.image != "" {
		img, err := verifiedImage(o, d)
		if err != nil {
			return err
		}
		want, devKeys = img.SHA, img.DevKeys()
	}
	wait("a volary is already in %s; starting it on its own disk (vault and journal kept)", d.Node)
	if _, err := checkPinnedBase(d.Node, want); err != nil {
		return err
	}
	ok("pinned base verified")
	if b, err := os.ReadFile(nodeFile("api-token")); err != nil || strings.TrimSpace(string(b)) == "" {
		return fmt.Errorf("%s has a disk but no api-token; volent will not guess it (volent reset starts over)", d.Node)
	}
	vars := nodeFile("vars.fd")
	if _, err := os.Stat(vars); err != nil {
		if kit.Vars != "" {
			err = copyFile(kit.Vars, vars)
		} else {
			err = blankVars(kit.Code, vars)
		}
		if err != nil {
			return err
		}
	}
	port := nodePort()
	if port <= 0 || !portFree(port) {
		p, err := freePort()
		if err != nil {
			return err
		}
		port = p
		os.WriteFile(nodeFile("port"), []byte(strconv.Itoa(port)+"\n"), 0o600)
	}
	stopLogKeeper()
	cidr, withIMDS := restartNet(d.Node)
	return bootFn(o, kit, d, port, cidr, withIMDS, devKeys, "VOLENT is up again on its own disk")
}

func portFree(p int) bool {
	l, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", p))
	if err != nil {
		return false
	}
	l.Close()
	return true
}

// boot starts QEMU on the node's overlay and waits for it to be healthy.
// bootFn is boot; a variable so tests need no QEMU.
var bootFn = boot

// checkHostFn is checkHost; a variable so tests need no QEMU.
var checkHostFn = checkHost

func boot(o upOpts, kit *hostKit, d dirs, port int, cidr string, withIMDS, devKeys bool, done string) error {
	vars := nodeFile("vars.fd")
	serial, err := startLogKeeper()
	if err != nil {
		return err
	}
	netdev := fmt.Sprintf("user,id=n0,net=%s,", cidr)
	if withIMDS {
		imds, err := imdsForward()
		if err != nil {
			return err
		}
		netdev += "guestfwd=tcp:169.254.169.254:80-" + imds + ","
	}
	netdev += fmt.Sprintf("hostfwd=tcp:127.0.0.1:%d-:%d", port, guestAPIPort)
	mem := envOr("VOLENT_MEM_MB", "2048")
	cpus := envOr("VOLENT_CPUS", "2")
	qargs := []string{
		"-name", "volent",
		"-machine", "q35", "-accel", kit.Accel, "-cpu", kit.CPU, "-smp", cpus, "-m", mem,
		"-drive", "if=pflash,format=raw,readonly=on,file=" + kit.Code,
		"-drive", "if=pflash,format=raw,file=" + vars,
		"-drive", "if=none,id=disk0,format=qcow2,file=" + nodeFile("disk.qcow2"),
		"-device", "virtio-blk-pci,drive=disk0",
		"-netdev", netdev,
		"-device", "virtio-net-pci,netdev=n0,romfile=",
		"-vga", "none", "-display", "none", "-monitor", "none",
		"-chardev", serial, "-serial", "chardev:ser0",
	}
	// A QEMU shipped with volent keeps its ROMs next to its firmware.
	if share := filepath.Dir(kit.Code); strings.HasPrefix(share, exeDir()) {
		qargs = append(qargs, "-L", share)
	}
	step("starting on %s (%s vCPU, %s MiB)", kit.AccelNote, cpus, mem)
	t0 := time.Now()
	pid, err := startDetached(kit.QEMU, qargs, nodeFile("qemu.err"), []string{"VOLENT_NODE_DIR=" + d.Node})
	if err != nil {
		return fmt.Errorf("QEMU did not start: %v", err)
	}
	os.WriteFile(nodeFile("qemu.pid"), []byte(strconv.Itoa(pid)+"\n"), 0o600)

	timeout, _ := strconv.Atoi(envOr("VOLENT_TIMEOUT", "300"))
	wait("waiting for the volary to report healthy...")
	var code int
	for i := 0; i < timeout; i++ {
		if nodePID() == 0 {
			b, _ := os.ReadFile(nodeFile("qemu.err"))
			tail := lastLines(nodeFile("serial.log"), 15)
			return fmt.Errorf("the volary stopped while starting.\n%s%s", b, tail)
		}
		if code, _ = health(port); code == 200 {
			break
		}
		time.Sleep(time.Second)
	}
	if code != 200 {
		return fmt.Errorf("no healthy answer after %ds (last HTTP status %d). It is still running: volent logs / volent down", timeout, code)
	}
	ok("%s -- healthy after %s", done, time.Since(t0).Round(time.Second))
	if devKeys {
		warn("preview image, signed with DEVELOPMENT keys: for trying VOLENT, not production")
	}
	fmt.Println()
	table([][2]string{
		{"control API", fmt.Sprintf("http://127.0.0.1:%d  (this machine only)", port)},
		{"node", d.Node},
		{"console log", "volent logs"},
		{"stop", "volent down (keeps its disk)"},
	})
	fmt.Println()
	if !linked() && !o.quiet {
		fmt.Printf("  %s\n\n", dim("Link to your account to see it in Control: volent link"))
	}
	return nil
}

// blankVars makes an empty UEFI variable store that fits QEMU's own x86_64
// firmware, which ships code and variables as one 4 MiB flash pair.
func blankVars(code, out string) error {
	st, err := os.Stat(code)
	if err != nil {
		return err
	}
	size := int64(4<<20) - st.Size()
	if size <= 0 {
		size = 540672
	}
	f, err := os.Create(out)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Truncate(size)
}

func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	defer out.Close()
	if _, err := sparseCopy(out, in); err != nil {
		return err
	}
	st, _ := in.Stat()
	return out.Truncate(st.Size())
}

// cloneFile copies src to dst, as a copy-on-write clone where the filesystem
// offers one (APFS, Btrfs, XFS) and as a sparse copy otherwise.
func cloneFile(src, dst string) error {
	switch runtime.GOOS {
	case "darwin":
		if exec.Command("/bin/cp", "-c", src, dst).Run() == nil {
			return nil
		}
	case "linux":
		if exec.Command("cp", "--reflink=auto", "--sparse=always", src, dst).Run() == nil {
			return nil
		}
	}
	return copyFile(src, dst)
}

func lastLines(path string, n int) string {
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	ls := strings.Split(strings.TrimRight(string(b), "\n"), "\n")
	if len(ls) > n {
		ls = ls[len(ls)-n:]
	}
	return strings.Join(ls, "\n")
}

// --- down, status, logs ---------------------------------------------------------

func cmdDown(args []string) error {
	unlock, err := takeLock()
	if err != nil {
		return err
	}
	defer unlock()
	pid := nodePID()
	if pid == 0 {
		stopLogKeeper()
		ok("not running (its disk, if any, is kept in %s)", getDirs().Node)
		return nil
	}
	wait("stopping the volary (pid %d)...", pid)
	stopProcess(pid, 10*time.Second)
	stopLogKeeper()
	os.Remove(nodeFile("qemu.pid"))
	ok("stopped; its disk (vault, journal) is kept in %s -- volent up starts it again, volent reset deletes it", getDirs().Node)
	return nil
}

type healthDoc struct {
	Status   string `json:"status"`
	Agents   int    `json:"agents"`
	UptimeMS int64  `json:"uptime_ms"`
	Memory   struct {
		Used  int64 `json:"used_bytes"`
		Total int64 `json:"total_bytes"`
	} `json:"memory"`
}

func cmdStatus(args []string) error {
	pid := nodePID()
	if pid == 0 {
		if n := nestedVolary(getDirs().Node); n != "" {
			fmt.Printf("  %s %s\n", orange("●"), "no volary in "+getDirs().Node+" itself; its node directory is "+n+": volent status --dir "+n)
			linkStatusLine()
			return nil
		}
		fmt.Printf("  %s %s\n", orange("●"), "stopped -- start it with: volent up")
		linkStatusLine()
		return nil
	}
	port := nodePort()
	code, body := health(port)
	var h healthDoc
	json.Unmarshal(body, &h)
	state := amber("● starting")
	if code == 200 {
		state = teal("● running")
	}
	label, _ := os.ReadFile(nodeFile("image-label"))
	fmt.Println()
	fmt.Printf("  %s  %s\n", bold("V O L E N T"), state)
	fmt.Println()
	rows := [][2]string{
		{"image", strings.TrimSpace(string(label))},
		{"pid", strconv.Itoa(pid)},
		{"control API", fmt.Sprintf("http://127.0.0.1:%d", port)},
		{"node", getDirs().Node},
	}
	if code == 200 {
		rows = append(rows,
			[2]string{"agents", strconv.Itoa(h.Agents)},
			[2]string{"uptime", (time.Duration(h.UptimeMS) * time.Millisecond).Round(time.Second).String()},
			[2]string{"memory", fmt.Sprintf("%d of %d MiB", h.Memory.Used>>20, h.Memory.Total>>20)})
	}
	table(rows)
	fmt.Println()
	linkStatusLine()
	return nil
}

func cmdLogs(args []string) error {
	n := 100
	if len(args) == 2 && args[0] == "-n" {
		n, _ = strconv.Atoi(args[1])
	}
	p := nodeFile("serial.log")
	if _, err := os.Stat(p); err != nil {
		return errors.New("no console log (is it running? volent status)")
	}
	fmt.Println(lastLines(p, n))
	return nil
}
