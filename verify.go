package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// The image signing key, ed25519 SubjectPublicKeyInfo in base64. A LITERAL,
// the same bytes as the Omarchy plugin and the engine's dist/install.sh: a
// verifier that downloads its own key verifies nothing.
const pubkeySPKIB64 = "MCowBQYDK2VwAyEA6q2sxOHtS3Bz3PLCVn33qKHiIWJ3D72Xv4P8WZen8r4="

var (
	reSHA  = regexp.MustCompile(`^[0-9a-f]{64}$`)
	reName = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)
)

type manifest struct {
	Path   string
	Bytes  []byte // exactly the bytes whose signature verified
	Fields map[string]string
}

func (m *manifest) F(k string) string { return m.Fields[k] }

// testKey replaces the pinned key in this package's own tests only (they
// cannot sign with VOLENT's real key). Nothing outside the tests sets it.
var testKey ed25519.PublicKey

func pinnedKey() ed25519.PublicKey {
	if testKey != nil {
		return testKey
	}
	der, err := base64.StdEncoding.DecodeString(pubkeySPKIB64)
	if err != nil {
		panic(err)
	}
	k, err := x509.ParsePKIXPublicKey(der)
	if err != nil {
		panic(err)
	}
	return k.(ed25519.PublicKey)
}

// verifyManifest reads <path> and <path>.sig once, checks the signature
// against the pinned key, and only then parses the same bytes.
func verifyManifest(path string) (*manifest, error) {
	body, err := readCapped(path, 65536)
	if err != nil {
		return nil, err
	}
	sigText, err := readCapped(path+".sig", 4096)
	if err != nil {
		return nil, refuse("there is no signature for "+path, "expected "+path+".sig next to it.")
	}
	sig, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(sigText)))
	if err != nil || len(sig) != ed25519.SignatureSize {
		return nil, refuse("the signature " + path + ".sig is not a base64 ed25519 signature.")
	}
	if !ed25519.Verify(pinnedKey(), body, sig) {
		return nil, refuse("THE MANIFEST SIGNATURE DOES NOT VERIFY.",
			path+" was not signed by VOLENT's image key, or it has been changed.")
	}
	m := &manifest{Path: path, Bytes: body, Fields: map[string]string{}}
	lines := strings.Split(string(body), "\n")
	if lines[0] != "VOLENT-IMAGE/1" {
		return nil, refuse("unrecognised manifest format.")
	}
	for _, l := range lines[1:] {
		if k, v, ok := strings.Cut(l, "="); ok {
			if _, seen := m.Fields[k]; !seen { // first value wins, as in the plugin
				m.Fields[k] = v
			}
		}
	}
	if !reName.MatchString(m.F("raw_name")) || !strings.HasSuffix(m.F("raw_name"), ".raw") {
		return nil, refuse("the signed manifest names no usable raw image.")
	}
	return m, nil
}

func readCapped(path string, max int64) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	b, err := io.ReadAll(io.LimitReader(f, max+1))
	if err != nil {
		return nil, err
	}
	if int64(len(b)) > max {
		return nil, fmt.Errorf("%s is larger than %d bytes", path, max)
	}
	return b, nil
}

func sha256File(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// image is a verified disk: the manifest's signature checked, then the
// disk's sha256 against the manifest.
type image struct {
	M      *manifest
	Disk   string
	Format string // raw or qcow2
	SHA    string
}

func (i *image) Label() string {
	return fmt.Sprintf("%s %s", i.M.F("product"), i.M.F("version"))
}

func (i *image) DevKeys() bool {
	return i.M.F("channel") != "release" || strings.HasPrefix(i.M.F("sb_key_provenance"), "dev-only")
}

func verifyImage(manPath string) (*image, error) {
	m, err := verifyManifest(manPath)
	if err != nil {
		return nil, err
	}
	ok("manifest signature verifies against the pinned VOLENT key")
	dir := filepath.Dir(manPath)
	raw := m.F("raw_name")
	qcow := strings.TrimSuffix(raw, ".raw") + ".qcow2"
	img := &image{M: m}
	var want string
	// The raw disk is preferred: it is what a slim download rebuilds into.
	if st, err := os.Stat(filepath.Join(dir, raw)); err == nil {
		img.Disk, img.Format, want = filepath.Join(dir, raw), "raw", m.F("raw_sha256")
		if strconv.FormatInt(st.Size(), 10) != m.F("raw_bytes") {
			return nil, refuse(fmt.Sprintf("%s is %d bytes; the signed manifest says %s.", img.Disk, st.Size(), m.F("raw_bytes")))
		}
	} else if _, err := os.Stat(filepath.Join(dir, qcow)); err == nil {
		img.Disk, img.Format, want = filepath.Join(dir, qcow), "qcow2", m.F("qcow2_sha256")
	} else {
		return nil, refuse("the manifest is here but the disk is not.", "looked for "+raw+" and "+qcow+" in "+dir)
	}
	if !reSHA.MatchString(want) {
		return nil, refuse("the signed manifest carries no sha256 for " + img.Format + ".")
	}
	wait("checking %s against the signed manifest...", filepath.Base(img.Disk))
	got, err := sha256File(img.Disk)
	if err != nil {
		return nil, err
	}
	if got != want {
		return nil, refuse("THE DISK DOES NOT MATCH THE SIGNED MANIFEST.", img.Disk, "hashes to  "+got, "manifest:  "+want)
	}
	img.SHA = got
	ok("image %s (%s, sha256 %s) verified", img.Label(), img.Format, got[:12])
	return img, nil
}

// findManifest finds the one *.manifest at a file or under a directory
// (two levels, hidden entries skipped: .incoming-* is a download in progress).
func findManifest(where string) (string, error) {
	st, err := os.Stat(where)
	if err != nil {
		return "", err
	}
	if !st.IsDir() {
		if strings.HasSuffix(where, ".manifest") {
			return where, nil
		}
		where = filepath.Dir(where)
	}
	var found []string
	for _, pat := range []string{"*.manifest", "*/*.manifest"} {
		ms, _ := filepath.Glob(filepath.Join(where, pat))
		for _, m := range ms {
			rel, _ := filepath.Rel(where, m)
			if !hiddenPart(rel) {
				found = append(found, m)
			}
		}
	}
	sort.Strings(found)
	switch len(found) {
	case 0:
		return "", os.ErrNotExist
	case 1:
		return found[0], nil
	}
	return "", fmt.Errorf("more than one image under %s; pick one with --image:\n  %s", where, strings.Join(found, "\n  "))
}

func hiddenPart(rel string) bool {
	for _, p := range strings.Split(filepath.ToSlash(rel), "/") {
		if strings.HasPrefix(p, ".") {
			return true
		}
	}
	return false
}

func cmdVerify(args []string) error {
	where := getDirs().Images
	if len(args) == 2 && args[0] == "--image" {
		where = args[1]
	}
	man, err := findManifest(where)
	if err != nil {
		return fmt.Errorf("no image found at %s (volent fetch gets the current one)", where)
	}
	_, err = verifyImage(man)
	return err
}

// Version ordering like `sort -V` for the rollback check: numeric runs compare
// as numbers.
func versionLess(a, b string) bool {
	split := func(s string) []string {
		return regexp.MustCompile(`\d+|\D+`).FindAllString(s, -1)
	}
	pa, pb := split(a), split(b)
	for i := 0; i < len(pa) && i < len(pb); i++ {
		if pa[i] == pb[i] {
			continue
		}
		na, ea := strconv.Atoi(pa[i])
		nb, eb := strconv.Atoi(pb[i])
		if ea == nil && eb == nil {
			return na < nb
		}
		return pa[i] < pb[i]
	}
	return len(pa) < len(pb)
}

var _ = bytes.Equal
