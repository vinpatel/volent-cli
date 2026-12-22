package main

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestVersionLess(t *testing.T) {
	cases := []struct {
		a, b string
		less bool
	}{
		{"1.0.0-dev", "1.0.1-dev", true},
		{"1.0.10", "1.0.9", false},
		{"1.2.0", "1.10.0", true},
		{"2.0.0", "2.0.0", false},
	}
	for _, c := range cases {
		if got := versionLess(c.a, c.b); got != c.less {
			t.Errorf("versionLess(%q,%q)=%v want %v", c.a, c.b, got, c.less)
		}
	}
}

func TestJobDetail(t *testing.T) {
	up := "  ✓ VOLENT is up -- healthy after 13s\n  ! public preview\n\n  control API  x\n  stop         volent down\n"
	if d := jobDetail(up); d != "VOLENT is up -- healthy after 13s" {
		t.Errorf("up detail = %q", d)
	}
	bad := "  ✓ manifest ok\nvolent: ✗ REFUSED: THE DISK DOES NOT MATCH THE SIGNED MANIFEST.\n    /x\n    hashes to y\n"
	if d := jobDetail(bad); !strings.HasPrefix(d, "REFUSED: THE DISK") {
		t.Errorf("refusal detail = %q", d)
	}
}

// writeSlim makes a gzip of data and a recipe file in dir.
func writeSlim(t *testing.T, dir string, data []byte, r slimRecipe) (string, string) {
	t.Helper()
	var b bytes.Buffer
	zw := gzip.NewWriter(&b)
	zw.Write(data)
	zw.Close()
	gz := filepath.Join(dir, "d.slim.gz")
	os.WriteFile(gz, b.Bytes(), 0o644)
	js, _ := json.Marshal(r)
	rp := filepath.Join(dir, "d.slim.json")
	os.WriteFile(rp, js, 0o644)
	return gz, rp
}

func TestRebuildSlim(t *testing.T) {
	dir := t.TempDir()
	// A disk of 3 x 64 KiB: A at 0, B at 128 KiB = A with one byte changed.
	const k = 64 << 10
	full := make([]byte, 3*k)
	for i := 0; i < k; i++ {
		full[i] = byte(i * 7)
	}
	copy(full[2*k:], full[:k])
	full[2*k+5] ^= 0xFF
	slim := append([]byte(nil), full...)
	clear(slim[2*k:])
	r := slimRecipe{Format: "volent-slim/1", RawBytes: int64(len(full)),
		Copy:  []slimCopy{{From: 0, To: 2 * k, Len: k}},
		Patch: []slimPatch{{At: 2*k + 5, Hex: hexByte(full[2*k+5])}}}
	gz, rp := writeSlim(t, dir, slim, r)
	out := filepath.Join(dir, "out.raw")
	if err := rebuildSlim(gz, rp, out, int64(len(full))); err != nil {
		t.Fatal(err)
	}
	got, _ := os.ReadFile(out)
	if !bytes.Equal(got, full) {
		t.Fatal("rebuilt disk differs")
	}

	// Every out-of-bounds or oversized recipe is refused before use.
	bad := []slimRecipe{
		{Format: "volent-slim/1", RawBytes: int64(len(full)), Copy: []slimCopy{{From: 0, To: 3 * k, Len: 1}}},
		{Format: "volent-slim/1", RawBytes: int64(len(full)), Copy: []slimCopy{{From: -1, To: 0, Len: 1}}},
		{Format: "volent-slim/1", RawBytes: int64(len(full)), Patch: []slimPatch{{At: 3*k - 1, Hex: "0000"}}},
		{Format: "volent-slim/1", RawBytes: int64(len(full)) + 1},
		{Format: "other", RawBytes: int64(len(full))},
	}
	for i, br := range bad {
		gz, rp := writeSlim(t, dir, slim, br)
		if err := rebuildSlim(gz, rp, out, int64(len(full))); err == nil {
			t.Errorf("bad recipe %d accepted", i)
		}
	}
	// A gzip that unpacks to more than the signed size is refused.
	gz, rp = writeSlim(t, dir, append(slim, 1), r)
	if err := rebuildSlim(gz, rp, out, int64(len(full))); err == nil {
		t.Error("oversized slim accepted")
	}
}

func hexByte(b byte) string {
	return string("0123456789abcdef"[b>>4]) + string("0123456789abcdef"[b&15])
}

type rw struct {
	in  io.Reader
	out bytes.Buffer
}

func (c *rw) Read(p []byte) (int, error)  { return c.in.Read(p) }
func (c *rw) Write(p []byte) (int, error) { return c.out.Write(p) }

func TestIMDS(t *testing.T) {
	dir := t.TempDir()
	os.WriteFile(filepath.Join(dir, "imds-session"), []byte("sess123\n"), 0o600)
	os.WriteFile(filepath.Join(dir, "user-data"), []byte("api_token: abc\n"), 0o600)
	run := func(req string) string {
		c := &rw{in: strings.NewReader(req)}
		serveIMDS(dir, c, time.Now().Add(time.Second))
		return c.out.String()
	}
	if out := run("PUT /latest/api/token HTTP/1.1\r\nContent-Length: 0\r\n\r\n"); !strings.Contains(out, "200 OK") || !strings.HasSuffix(out, "sess123") {
		t.Errorf("token: %q", out)
	}
	if out := run("GET /latest/user-data HTTP/1.1\r\nX-aws-ec2-metadata-token: sess123\r\n\r\n"); !strings.Contains(out, "api_token: abc") {
		t.Errorf("user-data: %q", out)
	}
	if out := run("GET /latest/user-data HTTP/1.1\r\nX-aws-ec2-metadata-token: wrong\r\n\r\n"); !strings.Contains(out, "401") || strings.Contains(out, "abc") {
		t.Errorf("no token: %q", out)
	}
	if out := run("GET /latest/meta-data/ HTTP/1.1\r\n\r\n"); !strings.Contains(out, "404") {
		t.Errorf("other: %q", out)
	}
	if out := run("GET / HTTP/1.1\r\n" + strings.Repeat("X: y\r\n", 40) + "\r\n"); out != "" {
		t.Errorf("too many headers answered: %q", out)
	}
	if out := run("GET /" + strings.Repeat("a", 5000) + " HTTP/1.1\r\n\r\n"); out != "" {
		t.Errorf("long line answered: %q", out)
	}
}

func TestPinnedKeyMatchesPlugin(t *testing.T) {
	b, err := os.ReadFile("../omarchy-volent/bin/volent")
	if err != nil {
		t.Skip("plugin checkout not next to this one")
	}
	if !strings.Contains(string(b), "VOLENT_PUBKEY_SPKI_B64='"+pubkeySPKIB64+"'") {
		t.Fatal("the pinned key differs from the Omarchy plugin's")
	}
}
