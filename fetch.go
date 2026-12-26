package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

// Images come only through your VOLENT account service (Control): there is no
// public download. Nothing fetched is trusted: the manifest must verify
// against the pinned key, and every file must hash to what the signed
// manifest says before it is kept. Signing in is not needed; when you are
// signed in, the fetch is sent with your sign-in so it is counted for you.

const imageMaxBytes = 2 << 30

var errNotFound = errors.New("not found")

// httpc downloads image files. A file URL answers with a redirect to a
// short-lived storage address: it is followed over https only, at most 3
// hops, and the sign-in header is never sent past the first hop.
var httpc = &http.Client{
	Timeout: 30 * time.Minute,
	CheckRedirect: func(req *http.Request, via []*http.Request) error {
		req.Header.Del("Authorization")
		if req.URL.Scheme != "https" {
			return errors.New("refusing a redirect away from https")
		}
		if len(via) > 3 {
			return errors.New("too many redirects")
		}
		return nil
	},
}

func userAgent() string {
	return fmt.Sprintf("volent/%s (%s; %s)", version, osName(), runtime.GOARCH)
}

// dl downloads url (https, or a local test Control) to out, refusing more
// than max bytes. token, if any, goes in the first request's header only.
func dl(url, token, out string, max int64, progress bool) error {
	if !strings.HasPrefix(url, "https://") && !reControl.MatchString(strings.Join(strings.SplitN(url, "/", 4)[:3], "/")) {
		return fmt.Errorf("refusing a non-https download")
	}
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", userAgent())
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := httpc.Do(req)
	if err != nil {
		return fmt.Errorf("the download failed (%v)", errors.Unwrap(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode == 404 {
		return errNotFound
	}
	if resp.StatusCode != 200 {
		return fmt.Errorf("the download answered HTTP %d", resp.StatusCode)
	}
	if resp.ContentLength > max {
		return fmt.Errorf("the download is %d bytes, more than the %d allowed", resp.ContentLength, max)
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
		return fmt.Errorf("the download is larger than %d bytes", max)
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
	_, err := fetchImage()
	return err
}

// imageOffer is Control's answer to GET /api/images/stable.
type imageOffer struct {
	Channel   string `json:"channel"`
	Version   string `json:"version"`
	Manifest  string `json:"manifest"`
	Signature string `json:"signature"`
	Files     []struct {
		Name string `json:"name"`
		URL  string `json:"url"`
		Size int64  `json:"size"`
	} `json:"files"`
}

// imageSource: where to ask, and the sign-in to send (only to the address
// the sign-in belongs to).
func imageSource() (base, token string, err error) {
	a := loadAccount()
	base = hostedBase(a)
	if err := checkBase(base); err != nil {
		return "", "", err
	}
	if a != nil && a.Control == base {
		token = a.token
	}
	return base, token, nil
}

func askOffer(base, token string) (*imageOffer, error) {
	c := &client{base: base, token: token}
	b, err := c.do("GET", "/api/images/stable", nil)
	if err != nil {
		var ae *apiError
		switch {
		case err == errSignedOut:
			// A stale sign-in: ask again without it.
			if token != "" {
				return askOffer(base, "")
			}
			return nil, err
		case errors.As(err, &ae) && ae.Code == "images_blocked":
			return nil, errors.New("image downloads are turned off for this account. Contact support, or use the hosted volaries: volent login")
		case errors.As(err, &ae) && (ae.Status == 503 || ae.Status == 404 || ae.Status == 0):
			return nil, errNoOffer
		}
		return nil, err
	}
	var o imageOffer
	if err := json.Unmarshal(b, &o); err != nil || o.Manifest == "" || o.Signature == "" {
		return nil, refuse("the image offer from " + base + " is not readable.")
	}
	return &o, nil
}

// previewURL is the public release that 0.1 downloaded from. It is asked only
// when Control has no image to offer (404/503/unreachable), and it is trusted
// no more than Control: the pointer only picks which manifest to ask for, the
// manifest must verify against the pinned key, and every file must hash to
// what that signed manifest says, by the very same code below.
var previewURL = envOr("VOLENT_PREVIEW_URL", "https://github.com/vinpatel/omarchy-volent/releases/download/preview")

// errNoOffer: the source has no image to offer right now (try the next one).
var errNoOffer = errors.New("no image offered")

// offerFromRelease reads the public release's pointer, manifest and signature
// into an imageOffer whose files live next to them. Nothing in it is trusted.
func offerFromRelease(base string) (*imageOffer, error) {
	if !strings.HasPrefix(base, "https://") && !reControl.MatchString(strings.Join(strings.SplitN(base, "/", 4)[:3], "/")) {
		return nil, errNoOffer
	}
	tmp, err := os.MkdirTemp("", "volent-offer-")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(tmp)
	read := func(name string, max int64) (string, error) {
		out := filepath.Join(tmp, "f")
		if err := dl(base+"/"+name, "", out, max, false); err != nil {
			return "", err
		}
		b, err := os.ReadFile(out)
		return string(b), err
	}
	ptr, err := read("PREVIEW", 1024)
	if err != nil {
		return nil, errNoOffer
	}
	stem := strings.TrimSpace(strings.SplitN(ptr, "\n", 2)[0])
	if !reName.MatchString(stem) {
		return nil, errNoOffer
	}
	man, err := read(stem+".manifest", 65536)
	if err != nil {
		return nil, errNoOffer
	}
	sig, err := read(stem+".manifest.sig", 4096)
	if err != nil {
		return nil, errNoOffer
	}
	o := &imageOffer{Channel: "preview", Manifest: man, Signature: sig}
	for _, ext := range []string{".slim.json", ".slim.gz", ".qcow2"} {
		o.Files = append(o.Files, struct {
			Name string `json:"name"`
			URL  string `json:"url"`
			Size int64  `json:"size"`
		}{Name: stem + ext, URL: base + "/" + stem + ext})
	}
	return o, nil
}

// fetchImage gets the current signed image through Control (or, when Control
// has none to offer, the public release) into <images>/current and returns
// the kept manifest's path. Either way the same verification decides.
func fetchImage() (string, error) {
	base, token, err := imageSource()
	if err != nil {
		return "", err
	}
	d := getDirs()
	if err := os.MkdirAll(d.Images, 0o755); err != nil {
		return "", err
	}
	in, err := os.MkdirTemp(d.Images, ".incoming-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(in)

	wait("asking your VOLENT account service for the current image...")
	o, err := askOffer(base, token)
	fileBase := base + "/api/images/"
	if errors.Is(err, errNoOffer) {
		wait("not offered there yet; asking the public signed release (checked the same way)...")
		ro, rerr := offerFromRelease(previewURL)
		if rerr != nil {
			return "", errors.New("no verified VOLENT image is available right now: your account service has none to offer yet and the public signed release could not be read. Nothing was downloaded or started. Try again later, or use a hosted volary: volent login")
		}
		o, token, fileBase = ro, "", previewURL+"/"
	} else if err != nil {
		return "", err
	}
	if len(o.Manifest) > 65536 || len(o.Signature) > 4096 {
		return "", refuse("the image offer's manifest or signature is too large.")
	}
	// The exact served bytes are what gets verified (and kept).
	tmpMan := filepath.Join(in, "offer.manifest")
	os.WriteFile(tmpMan, []byte(o.Manifest), 0o644)
	os.WriteFile(tmpMan+".sig", []byte(o.Signature), 0o644)
	m, err := verifyManifest(tmpMan)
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
	stem := strings.TrimSuffix(m.F("raw_name"), ".raw")
	if !reName.MatchString(stem) || stem == m.F("raw_name") {
		return "", refuse("the signed manifest names no usable disk.")
	}
	man := filepath.Join(in, stem+".manifest")
	os.Rename(tmpMan, man)
	os.Rename(tmpMan+".sig", man+".sig")

	// An older signed image than one this machine already had is refused, so
	// a stale offer cannot roll it back to an image with known bugs.
	verFile := filepath.Join(d.Images, ".preview-version")
	if have, err := os.ReadFile(verFile); err == nil && os.Getenv("VOLENT_ALLOW_OLDER") == "" {
		h := strings.TrimSpace(string(have))
		if h != ver && versionLess(ver, h) {
			return "", refuse("the image offered is "+ver+", older than "+h+", which this machine already had.",
				"An older signed image can carry bugs that are since fixed, so it is not taken.",
				"To go back on purpose: VOLENT_ALLOW_OLDER=1 volent fetch")
		}
	}
	dest := filepath.Join(d.Images, "current")
	if old, err := os.ReadFile(filepath.Join(dest, stem+".manifest")); err == nil && string(old) == string(m.Bytes) {
		if _, err := verifyImage(filepath.Join(dest, stem+".manifest")); err == nil {
			ok("already have the current image (%s)", ver)
			return filepath.Join(dest, stem+".manifest"), nil
		}
	}

	// Only files the offer lists, from the offer's own address.
	files := map[string]string{}
	for _, f := range o.Files {
		if reName.MatchString(f.Name) && strings.HasPrefix(f.URL, fileBase) {
			files[f.Name] = f.URL
		}
	}
	get := func(name, out string, max int64, progress bool) error {
		u, found := files[name]
		if !found {
			return errNotFound
		}
		return dl(u, token, out, max, progress)
	}

	fmt.Println()
	if strings.HasPrefix(m.F("sb_key_provenance"), "dev") {
		fmt.Printf("  %s %s %s\n\n", amber("PREVIEW"), bold(m.F("product")+" "+ver), dim("signed with DEVELOPMENT keys: for trying VOLENT, not for production"))
	} else {
		fmt.Printf("  %s\n\n", bold(m.F("product")+" "+ver))
	}

	// The slim download (one update slot, rebuilt here) is about half the
	// size. Where it is not offered, the full qcow2 is fetched instead.
	if err := fetchSlim(get, in, stem, m); err != nil {
		if !errors.Is(err, errNotFound) {
			return "", err
		}
		qcow := stem + ".qcow2"
		if !reSHA.MatchString(m.F("qcow2_sha256")) {
			return "", refuse("the signed manifest carries no sha256 for the qcow2 image.")
		}
		step("downloading %s", qcow)
		if err := get(qcow, filepath.Join(in, qcow), imageMaxBytes, true); err != nil {
			if errors.Is(err, errNotFound) {
				return "", refuse("the image offer has no disk file for " + stem + ".")
			}
			return "", fmt.Errorf("the download of %s failed: %v", qcow, err)
		}
	}

	// The same check `volent up` makes: signature again, then the disk's hash.
	if _, err := verifyImage(man); err != nil {
		return "", err
	}
	for _, f := range []string{stem + ".slim.gz", stem + ".slim.json"} {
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
	// The 0.1 cache of the public preview: replaced by this one.
	os.RemoveAll(filepath.Join(d.Images, "preview"))
	os.WriteFile(verFile, []byte(ver+"\n"), 0o644)
	ok("verified and kept in %s", dest)
	return filepath.Join(dest, stem+".manifest"), nil
}
