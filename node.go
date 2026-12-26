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
	if !procMatches(pid, nodeFile("disk.qcow2")) {
		return 0
	}
	return pid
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
	kit, err := checkHost() // before a download this machine could not boot
	if err != nil {
		return err
	}
	d := getDirs()
	where := d.Images
	if o.image != "" {
		where = o.image
	}
	man, err := findManifest(where)
	if err != nil {
		if o.image != "" || o.noFetch {
			return fmt.Errorf("no VOLENT image at %s (volent fetch gets the current one)", where)
		}
		wait("no image here yet; fetching it (about 65 MB, verified before use)")
		if man, err = fetchImage(); err != nil {
			return err
		}
	}
	img, err := verifyImage(man)
	if err != nil {
		return err
	}

	// QEMU splits -netdev and -drive on ','.
	if strings.Contains(d.Node, ",") {
		return fmt.Errorf("paths with ',' are not supported: %s", d.Node)
	}
	stopLogKeeper()
	os.RemoveAll(d.Node)
	if err := os.MkdirAll(d.Node, 0o700); err != nil {
		return err
	}

	// QEMU must read exactly the bytes that were verified, so the disk is
	// pinned into this node's private directory (a clone where the filesystem
	// can), made read-only, and checked again. Changing the original
	// afterwards changes nothing here. The pinned disk is never written: the
	// volary runs on a throwaway overlay.
	wait("pinning the verified disk for this volary...")
	base := nodeFile("base." + img.Format)
	if err := cloneFile(img.Disk, base); err != nil {
		return err
	}
	os.Chmod(base, 0o400)
	if got, err := sha256File(base); err != nil || got != img.SHA {
		return refuse("the disk changed while it was being copied.", "verified "+img.SHA, "copied   "+got)
	}
	os.WriteFile(nodeFile("image"), []byte(img.Disk+"\n"), 0o600)
	os.WriteFile(nodeFile("image-label"), []byte(img.M.F("version")+"\n"), 0o600)
	if out, err := exec.Command(kit.QEMUImg, "create", "-q", "-f", "qcow2", "-F", img.Format, "-b", base, nodeFile("disk.qcow2")).CombinedOutput(); err != nil {
		return fmt.Errorf("qemu-img: %v: %s", err, out)
	}
	vars := nodeFile("vars.fd")
	if kit.Vars != "" {
		if err := copyFile(kit.Vars, vars); err != nil {
			return err
		}
	} else if err := blankVars(kit.Code, vars); err != nil {
		return err
	}

	// A fresh API credential per boot. The volary learns it the way it would in
	// a cloud: as user-data from the metadata service (IMDSv2), served by this
	// program for 169.254.169.254:80 inside QEMU's private network.
	token := randHex(32)
	os.WriteFile(nodeFile("user-data"), []byte("api_token: "+token+"\napi_bind: 0.0.0.0\n"), 0o600)
	os.WriteFile(nodeFile("api-token"), []byte(token+"\n"), 0o600)
	os.WriteFile(nodeFile("imds-session"), []byte(randHex(24)+"\n"), 0o600)

	port, err := freePort()
	if err != nil {
		return err
	}
	os.WriteFile(nodeFile("port"), []byte(strconv.Itoa(port)+"\n"), 0o600)

	serial, err := startLogKeeper()
	if err != nil {
		return err
	}
	imds, err := imdsForward()
	if err != nil {
		return err
	}
	mem := envOr("VOLENT_MEM_MB", "2048")
	cpus := envOr("VOLENT_CPUS", "2")
	qargs := []string{
		"-name", "volent",
		"-machine", "q35", "-accel", kit.Accel, "-cpu", kit.CPU, "-smp", cpus, "-m", mem,
		"-drive", "if=pflash,format=raw,readonly=on,file=" + kit.Code,
		"-drive", "if=pflash,format=raw,file=" + vars,
		"-drive", "if=none,id=disk0,format=qcow2,file=" + nodeFile("disk.qcow2"),
		"-device", "virtio-blk-pci,drive=disk0",
		"-netdev", fmt.Sprintf("user,id=n0,net=169.254.169.0/24,guestfwd=tcp:169.254.169.254:80-%s,hostfwd=tcp:127.0.0.1:%d-:%d", imds, port, guestAPIPort),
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
	ok("VOLENT is up -- healthy after %s", time.Since(t0).Round(time.Second))
	if img.DevKeys() {
		warn("preview image, signed with DEVELOPMENT keys: for trying VOLENT, not production")
	}
	fmt.Println()
	table([][2]string{
		{"control API", fmt.Sprintf("http://127.0.0.1:%d  (this machine only)", port)},
		{"console log", "volent logs"},
		{"stop", "volent down"},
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
		os.RemoveAll(getDirs().Node)
		ok("not running")
		return nil
	}
	wait("stopping the volary (pid %d)...", pid)
	stopProcess(pid, 10*time.Second)
	stopLogKeeper()
	os.RemoveAll(getDirs().Node)
	ok("stopped; its scratch disk is gone (the verified image is kept)")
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
