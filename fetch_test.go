package main

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

// imageWorld: a TLS Control offering an image, and a TLS storage host (a
// different address) its file URLs redirect to.
type imageWorld struct {
	mu        sync.Mutex
	ctl, blob *httptest.Server
	key       ed25519.PrivateKey
	disk      []byte
	badSig    bool
	blocked   bool
	noOffer   bool     // Control answers 404 (its image endpoint is not deployed yet)
	ctlAuth   []string // Authorization seen by Control's file endpoint
	blobAuth  []string // Authorization seen by the storage host
	agents    []string
}

func newImageWorld(t *testing.T) *imageWorld {
	w := &imageWorld{disk: []byte(strings.Repeat("volent disk ", 1000))}
	_, w.key, _ = ed25519.GenerateKey(rand.Reader)
	testKey = w.key.Public().(ed25519.PublicKey)
	t.Cleanup(func() { testKey = nil })
	w.blob = httptest.NewTLSServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		w.mu.Lock()
		w.blobAuth = append(w.blobAuth, r.Header.Get("Authorization"))
		w.mu.Unlock()
		rw.Write(w.disk)
	}))
	w.ctl = httptest.NewTLSServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		w.mu.Lock()
		w.agents = append(w.agents, r.Header.Get("User-Agent"))
		w.mu.Unlock()
		switch {
		case r.URL.Path == "/api/images/stable":
			if w.noOffer {
				rw.WriteHeader(404)
				return
			}
			if w.blocked {
				rw.WriteHeader(403)
				rw.Write([]byte(`{"error":"","code":"images_blocked"}`))
				return
			}
			sum := sha256.Sum256(w.disk)
			man := "VOLENT-IMAGE/1\nproduct=VOLENT\nversion=1.0.0\nchannel=dev\nsb_key_provenance=dev-only test\n" +
				"raw_name=volent-t.raw\nraw_bytes=999\nraw_sha256=" + strings.Repeat("0", 64) + "\nqcow2_sha256=" + hex.EncodeToString(sum[:]) + "\n"
			sig := base64.StdEncoding.EncodeToString(ed25519.Sign(w.key, []byte(man)))
			if w.badSig {
				man += "extra=1\n"
			}
			json.NewEncoder(rw).Encode(map[string]any{"channel": "stable", "version": "1.0.0", "manifest": man, "signature": sig,
				"files": []map[string]any{{"name": "volent-t.qcow2", "url": w.ctl.URL + "/api/images/stable/files/volent-t.qcow2", "size": len(w.disk)}}})
		case strings.HasPrefix(r.URL.Path, "/api/images/stable/files/"):
			w.mu.Lock()
			w.ctlAuth = append(w.ctlAuth, r.Header.Get("Authorization"))
			w.mu.Unlock()
			http.Redirect(rw, r, w.blob.URL+"/signed/blob?x=1", http.StatusFound)
		default:
			rw.WriteHeader(404)
		}
	}))
	t.Cleanup(w.ctl.Close)
	t.Cleanup(w.blob.Close)
	tr := w.ctl.Client().Transport // httptest servers share one test certificate
	oldH, oldA := httpc.Transport, apic.Transport
	httpc.Transport, apic.Transport = tr, tr
	t.Cleanup(func() { httpc.Transport, apic.Transport = oldH, oldA })
	t.Setenv("VOLENT_CONFIG_DIR", t.TempDir())
	t.Setenv("VOLENT_IMAGES_DIR", t.TempDir())
	t.Setenv("VOLENT_CONTROL_URL", w.ctl.URL)
	t.Setenv("NO_COLOR", "1")
	return w
}

func TestFetchThroughControlSignedIn(t *testing.T) {
	w := newImageWorld(t)
	signIn(t, w.ctl.URL)
	out, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err != nil {
		t.Fatalf("fetch: %v\n%s", err, out)
	}
	if len(w.ctlAuth) != 1 || w.ctlAuth[0] != "Bearer "+testToken {
		t.Errorf("Control's file endpoint saw %q, want the sign-in", w.ctlAuth)
	}
	if len(w.blobAuth) != 1 || w.blobAuth[0] != "" {
		t.Fatalf("the storage host saw Authorization %q: the sign-in leaked past the redirect", w.blobAuth)
	}
	if !strings.HasPrefix(w.agents[0], "volent/"+version+" (") {
		t.Errorf("User-Agent = %q", w.agents[0])
	}
	if strings.Contains(out, "github.com") || strings.Contains(out, w.blob.URL) || strings.Contains(out, testToken) {
		t.Errorf("a download address or the token was shown:\n%s", out)
	}
	man, err := findManifest(getDirs().Images)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := capture(t, func() error { _, err := verifyImage(man); return err }); err != nil {
		t.Fatalf("kept image does not verify: %v", err)
	}
}

func TestFetchAnonymous(t *testing.T) {
	w := newImageWorld(t)
	if out, err := capture(t, func() error { _, err := fetchImage(); return err }); err != nil {
		t.Fatalf("anonymous fetch: %v\n%s", err, out)
	}
	if w.ctlAuth[0] != "" || w.blobAuth[0] != "" {
		t.Errorf("sent Authorization without a sign-in: %q %q", w.ctlAuth, w.blobAuth)
	}
}

func TestFetchRefusesBadSignature(t *testing.T) {
	w := newImageWorld(t)
	w.badSig = true
	_, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err == nil || !strings.Contains(err.Error(), "SIGNATURE DOES NOT VERIFY") {
		t.Fatalf("err = %v", err)
	}
	if len(w.blobAuth) != 0 {
		t.Error("downloaded a disk for an unverified manifest")
	}
	if _, err := findManifest(getDirs().Images); err == nil {
		t.Error("kept something after a refusal")
	}
}

func TestFetchRefusesBadDisk(t *testing.T) {
	w := newImageWorld(t)
	orig := w.disk
	// The manifest is built from w.disk at offer time; change the bytes served after.
	w.ctl.Config.Handler = wrapAfterOffer(w.ctl.Config.Handler, func() { w.disk = append([]byte("X"), orig[1:]...) })
	_, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err == nil || !strings.Contains(err.Error(), "DOES NOT MATCH") {
		t.Fatalf("err = %v", err)
	}
	if _, err := findManifest(getDirs().Images); err == nil {
		t.Error("kept a disk that does not match")
	}
}

func wrapAfterOffer(h http.Handler, after func()) http.Handler {
	return http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		h.ServeHTTP(rw, r)
		if r.URL.Path == "/api/images/stable" {
			after()
		}
	})
}

func TestFetchBlocked(t *testing.T) {
	w := newImageWorld(t)
	w.blocked = true
	_, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err == nil || !strings.Contains(err.Error(), "turned off") {
		t.Fatalf("err = %v", err)
	}
}

func TestRedirectRefusesHTTPAndLongChains(t *testing.T) {
	req, _ := http.NewRequest("GET", "http://x.example/", nil)
	req.Header.Set("Authorization", "Bearer x")
	if err := httpc.CheckRedirect(req, nil); err == nil || req.Header.Get("Authorization") != "" {
		t.Error("followed a redirect to http, or kept the header")
	}
	req, _ = http.NewRequest("GET", "https://x.example/", nil)
	if err := httpc.CheckRedirect(req, make([]*http.Request, 4)); err == nil {
		t.Error("followed more than 3 redirects")
	}
}
