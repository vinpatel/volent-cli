package main

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Where the public preview is published. Nothing fetched from there is
// trusted: the pointer only chooses which signed manifest to ask for, the
// manifest must verify against the pinned key, and the disk must hash to what
// the manifest says before it is kept.
var previewURL = envOr("VOLENT_PREVIEW_URL", "https://github.com/vinpatel/omarchy-volent/releases/download/preview")

const (
	signupURL       = "https://app.volent.dev/signup"
	previewMaxBytes = 2 << 30
)

var errNotFound = errors.New("not found")

var httpc = &http.Client{
	Timeout: 30 * time.Minute,
	CheckRedirect: func(req *http.Request, via []*http.Request) error {
		if req.URL.Scheme != "https" {
			return errors.New("refusing a redirect away from https")
		}
		if len(via) > 10 {
			return errors.New("too many redirects")
		}
		return nil
	},
}

// dl downloads url (https only) to out, refusing more than max bytes.
func dl(url, out string, max int64, progress bool) error {
	if !strings.HasPrefix(url, "https://") && !strings.HasPrefix(url, "http://127.0.0.1") {
		return fmt.Errorf("refusing a non-https download: %s", url)
	}
	resp, err := httpc.Get(url)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode == 404 {
		return errNotFound
	}
	if resp.StatusCode != 200 {
		return fmt.Errorf("%s: HTTP %d", url, resp.StatusCode)
	}
	if resp.ContentLength > max {
		return fmt.Errorf("%s is %d bytes, more than the %d allowed", url, resp.ContentLength, max)
	}
	f, err := os.OpenFile(out, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	var w io.Writer = f
	var pb *progressBar
	if progress && colourOrTTY() {
		pb = &progressBar{total: resp.ContentLength, start: time.Now()}
		w = io.MultiWriter(f, pb)
	}
	n, err := io.Copy(w, io.LimitReader(resp.Body, max+1))
	if pb != nil {
		pb.done()
	}
	if err != nil {
		return err
	}
	if n > max {
		return fmt.Errorf("%s is larger than %d bytes", url, max)
	}
	return f.Close()
}

func colourOrTTY() bool {
	fi, err := os.Stdout.Stat()
	return err == nil && fi.Mode()&os.ModeCharDevice != 0
}

type progressBar struct {
	total, n int64
	start    time.Time
	last     time.Time
}

func (p *progressBar) Write(b []byte) (int, error) {
	p.n += int64(len(b))
	if time.Since(p.last) > 150*time.Millisecond {
		p.last = time.Now()
		p.draw()
	}
	return len(b), nil
}

func (p *progressBar) draw() {
	const width = 28
	frac := 0.0
	if p.total > 0 {
		frac = float64(p.n) / float64(p.total)
	}
	fill := int(frac * width)
	bar := teal(strings.Repeat("━", fill)) + dim(strings.Repeat("━", width-fill))
	fmt.Printf("\r  %s %s %5.1f / %.1f MB", dim("↓"), bar, float64(p.n)/1e6, float64(p.total)/1e6)
}

func (p *progressBar) done() { p.draw(); fmt.Println() }

func cmdFetch(args []string) error {
	_, err := fetchPreview()
	return err
}

// fetchPreview downloads the public preview into <images>/preview and
// returns the kept manifest's path.
func fetchPreview() (string, error) {
	d := getDirs()
	if err := os.MkdirAll(d.Images, 0o755); err != nil {
		return "", err
	}
	in, err := os.MkdirTemp(d.Images, ".incoming-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(in)

	wait("asking for the current public preview...")
	if err := dl(previewURL+"/PREVIEW", filepath.Join(in, "PREVIEW"), 1024, false); err != nil {
		return "", fmt.Errorf("the public preview is not available right now (%v).\n  Sign up and the team will send the image: %s", err, signupURL)
	}
	ptr, _ := os.ReadFile(filepath.Join(in, "PREVIEW"))
	base := strings.TrimSpace(strings.SplitN(string(ptr), "\n", 2)[0])
	if !reName.MatchString(base) {
		return "", refuse("the preview pointer names no usable image.")
	}
	man := filepath.Join(in, base+".manifest")
	if err := dl(previewURL+"/"+base+".manifest", man, 65536, false); err != nil {
		return "", fmt.Errorf("could not download the manifest for %s: %v", base, err)
	}
	if err := dl(previewURL+"/"+base+".manifest.sig", man+".sig", 4096, false); err != nil {
		return "", fmt.Errorf("could not download the manifest signature for %s: %v", base, err)
	}
	m, err := verifyManifest(man)
	if err != nil {
		return "", err
	}
	ok("manifest signature verifies against the pinned VOLENT key")
	if ch := m.F("channel"); ch != "dev" && ch != "release" {
		return "", refuse("the signed manifest has an unknown channel '" + ch + "'.")
	}
	ver := m.F("version")
	if ver == "" || m.F("sb_key_provenance") == "" {
		return "", refuse("the signed manifest carries no version or key provenance.")
	}

	// An older signed preview than one this machine already had is refused, so
	// a stale mirror cannot roll it back to an image with known bugs.
	verFile := filepath.Join(d.Images, ".preview-version")
	if have, err := os.ReadFile(verFile); err == nil && os.Getenv("VOLENT_ALLOW_OLDER") == "" {
		h := strings.TrimSpace(string(have))
		if h != ver && versionLess(ver, h) {
			return "", refuse("the preview offered is "+ver+", older than "+h+", which this machine already had.",
				"An older signed image can carry bugs that are since fixed, so it is not taken.",
				"To go back on purpose: VOLENT_ALLOW_OLDER=1 volent fetch")
		}
	}
	dest := filepath.Join(d.Images, "preview")
	if old, err := os.ReadFile(filepath.Join(dest, base+".manifest")); err == nil && string(old) == string(m.Bytes) {
		if _, err := verifyImage(filepath.Join(dest, base+".manifest")); err == nil {
			ok("already have the current preview (%s)", ver)
			return filepath.Join(dest, base+".manifest"), nil
		}
	}

	fmt.Println()
	fmt.Printf("  %s %s %s\n", amber("PUBLIC PREVIEW"), bold(m.F("product")+" "+ver), dim("signed with DEVELOPMENT keys: for trying VOLENT, not for production"))
	fmt.Println()

	// The slim download (one update slot, rebuilt here) is about half the
	// size. Where it is not published, the full qcow2 is fetched instead.
	if err := fetchSlim(previewURL+"/"+base, in, m); err != nil {
		if !errors.Is(err, errNotFound) {
			return "", err
		}
		qcow := strings.TrimSuffix(m.F("raw_name"), ".raw") + ".qcow2"
		if !reSHA.MatchString(m.F("qcow2_sha256")) {
			return "", refuse("the signed manifest carries no sha256 for the qcow2 image.")
		}
		step("downloading %s", qcow)
		if err := dl(previewURL+"/"+qcow, filepath.Join(in, qcow), previewMaxBytes, true); err != nil {
			return "", fmt.Errorf("the download of %s failed: %v", qcow, err)
		}
	}

	// The same check `volent up` makes: signature again, then the disk's hash.
	if _, err := verifyImage(man); err != nil {
		return "", err
	}
	os.Remove(filepath.Join(in, "PREVIEW"))
	for _, f := range []string{base + ".slim.gz", base + ".slim.json"} {
		os.Remove(filepath.Join(in, f))
	}
	os.Chmod(in, 0o755)
	os.RemoveAll(dest + ".old")
	if _, err := os.Stat(dest); err == nil {
		if err := os.Rename(dest, dest+".old"); err != nil {
			return "", err
		}
	}
	if err := os.Rename(in, dest); err != nil {
		return "", err
	}
	os.RemoveAll(dest + ".old")
	os.WriteFile(verFile, []byte(ver+"\n"), 0o644)
	ok("kept in %s", dest)
	return filepath.Join(dest, base+".manifest"), nil
}
