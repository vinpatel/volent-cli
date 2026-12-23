package main

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

const testToken = "vlt_test_token_0123456789abcdef0123456789abcdef"

// fakeControl is a small stand-in for Control's user API (handoff 1.2-1.8).
type fakeControl struct {
	mu        sync.Mutex
	collects  int
	volaries  []volary
	approvals []approval
	decided   map[string]string
	model     map[string]string
	revoked   bool
	expired   bool // every /api/v1 call answers 401
	key       ed25519.PrivateKey
	signAs    string // node id to claim (defaults to the real key)
}

func (f *fakeControl) handler(t *testing.T) http.Handler {
	mux := http.NewServeMux()
	base := func(r *http.Request) string { return "http://" + r.Host }
	mux.HandleFunc("POST /api/login/start", func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]any{"device_code": "dev-123", "user_code": "ABCD-EFGH",
			"verify_url": base(r) + "/device/ABCD-EFGH", "interval": 1, "expires_in": 60})
	})
	mux.HandleFunc("POST /api/login/collect", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		f.collects++
		n := f.collects
		f.mu.Unlock()
		if n < 2 {
			w.WriteHeader(202)
			w.Write([]byte(`{"status":"pending"}`))
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"status": "ok", "token": testToken, "expires_at": "2027-03-22T00:00:00Z",
			"email": "vin@example.com", "role": "owner", "org": map[string]string{"name": "Vin's org", "slug": "vin"}})
	})
	auth := func(h http.HandlerFunc) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if f.expired || f.revoked || r.Header.Get("Authorization") != "Bearer "+testToken {
				w.WriteHeader(401)
				w.Write([]byte(`{"error":"signed out","code":"signed_out"}`))
				return
			}
			h(w, r)
		}
	}
	mux.HandleFunc("GET /api/v1/me", auth(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"email":"vin@example.com"}`))
	}))
	mux.HandleFunc("DELETE /api/v1/session", auth(func(w http.ResponseWriter, r *http.Request) {
		f.revoked = true
		w.WriteHeader(204)
	}))
	mux.HandleFunc("GET /api/v1/volaries", auth(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]any{"items": f.volaries})
	}))
	mux.HandleFunc("GET /api/v1/volaries/{v}/approvals", auth(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]any{"items": f.approvals})
	}))
	mux.HandleFunc("POST /api/v1/volaries/{v}/approvals/{agent}", auth(func(w http.ResponseWriter, r *http.Request) {
		var b map[string]string
		json.NewDecoder(r.Body).Decode(&b)
		f.decided = map[string]string{"agent": r.PathValue("agent"), "volary": r.PathValue("v"), "decision": b["decision"], "sha": b["artifact_sha256"]}
		w.Write([]byte(`{}`))
	}))
	mux.HandleFunc("PUT /api/v1/volaries/{v}/model", auth(func(w http.ResponseWriter, r *http.Request) {
		json.NewDecoder(r.Body).Decode(&f.model)
		w.Write([]byte(`{"provider":"anthropic","model":"claude-sonnet-5-5","key_fingerprint":"sha256:abcd"}`))
	}))
	mux.HandleFunc("POST /api/v1/volaries/{v}/records", auth(func(w http.ResponseWriter, r *http.Request) {
		var b map[string]string
		json.NewDecoder(r.Body).Decode(&b)
		w.Write(signedRecord(f.key, b["nonce"], f.signAs))
	}))
	return mux
}

func signedRecord(key ed25519.PrivateKey, nonce, claim string) []byte {
	pub := hex.EncodeToString(key.Public().(ed25519.PublicKey))
	if claim == "" {
		claim = pub
	}
	payload, _ := json.Marshal(map[string]any{"nonce": nonce, "node": map[string]string{"id": claim},
		"image": map[string]string{"product": "VOLENT", "version": "1.0.0"}, "boot": map[string]string{"profile": "full_chain"}})
	sig := ed25519.Sign(key, payload)
	env, _ := json.Marshal(map[string]any{"payload": base64.StdEncoding.EncodeToString(payload),
		"signature": map[string]string{"alg": "ed25519", "public_key": pub, "value": hex.EncodeToString(sig)}})
	return env
}

func setup(t *testing.T) (*fakeControl, string) {
	t.Helper()
	_, key, _ := ed25519.GenerateKey(rand.Reader)
	f := &fakeControl{key: key, volaries: []volary{{Name: "only-one", State: "running", Where: "hosted", Online: true}}}
	srv := httptest.NewServer(f.handler(t))
	t.Cleanup(srv.Close)
	cfg := filepath.Join(t.TempDir(), "volent")
	t.Setenv("VOLENT_CONFIG_DIR", cfg)
	t.Setenv("VOLENT_CONTROL_URL", srv.URL)
	t.Setenv("VOLENT_NO_BROWSER", "1")
	t.Setenv("NO_COLOR", "1")
	loginTick = time.Millisecond
	return f, srv.URL
}

// capture runs fn with stdout and stderr captured.
func capture(t *testing.T, fn func() error) (string, error) {
	t.Helper()
	r, w, _ := os.Pipe()
	so, se := os.Stdout, os.Stderr
	os.Stdout, os.Stderr = w, w
	done := make(chan string)
	go func() { b, _ := io.ReadAll(r); done <- string(b) }()
	err := fn()
	w.Close()
	os.Stdout, os.Stderr = so, se
	return <-done, err
}

func signIn(t *testing.T, url string) {
	t.Helper()
	if err := saveSignIn(url, testToken, "vin@example.com", "Vin's org", "owner", ""); err != nil {
		t.Fatal(err)
	}
}

func TestLoginFlowSavesPrivateFiles(t *testing.T) {
	f, url := setup(t)
	out, err := capture(t, func() error { return cmdLogin(nil) })
	if err != nil {
		t.Fatalf("login: %v\n%s", err, out)
	}
	if f.collects < 2 {
		t.Errorf("collect polled %d times, want >= 2 (pending first)", f.collects)
	}
	if !strings.Contains(out, "ABCD-EFGH") || !strings.Contains(out, url+"/device/ABCD-EFGH") {
		t.Errorf("code or URL not shown:\n%s", out)
	}
	if strings.Contains(out, testToken) {
		t.Fatal("the token was printed")
	}
	st, _ := os.Stat(configDir())
	if st.Mode().Perm() != 0o700 {
		t.Errorf("config dir mode %v, want 0700", st.Mode().Perm())
	}
	for _, n := range []string{"token", "control", "account"} {
		st, err := os.Stat(cfgFile(n))
		if err != nil || st.Mode().Perm() != 0o600 {
			t.Errorf("%s: %v mode %v, want 0600", n, err, st)
		}
	}
	if readCfg("token") != testToken || readCfg("control") != url {
		t.Error("token or control not saved")
	}
	a := loadAccount()
	if a.Email != "vin@example.com" || a.Org != "Vin's org" || a.Role != "owner" {
		t.Errorf("account = %+v", a)
	}
	// logout revokes and forgets
	if _, err := capture(t, func() error { return cmdLogout(nil) }); err != nil {
		t.Fatal(err)
	}
	if !f.revoked || loadAccount() != nil {
		t.Error("logout did not revoke and forget the sign-in")
	}
}

func TestSignedOutOn401(t *testing.T) {
	f, url := setup(t)
	signIn(t, url)
	f.expired = true
	c, err := newClient()
	if err != nil {
		t.Fatal(err)
	}
	_, err = c.volaries()
	if err != errSignedOut || !strings.Contains(err.Error(), "volent login") {
		t.Fatalf("err = %v, want the signed-out message", err)
	}
	out, err := capture(t, func() error { return cmdHostedStatus([]string{"--json"}) })
	if err != nil {
		t.Fatal(err)
	}
	var doc statusDoc
	if json.Unmarshal([]byte(out), &doc) != nil || doc.SignedIn {
		t.Errorf("status --json = %s, want signed_in false", out)
	}
}

func TestNonHTTPSRefused(t *testing.T) {
	setup(t)
	t.Setenv("VOLENT_CONTROL_URL", "http://evil.example.com")
	if err := cmdLogin(nil); err == nil || !strings.Contains(err.Error(), "https") {
		t.Fatalf("err = %v, want an https refusal", err)
	}
}

func TestStatusJSON(t *testing.T) {
	f, url := setup(t)
	signIn(t, url)
	f.volaries = []volary{{Name: "a", State: "running", Approvals: 2}, {Name: "b", State: "stopped", Approvals: 1}}
	out, _ := capture(t, func() error { return cmdHostedStatus([]string{"--json"}) })
	var doc statusDoc
	if err := json.Unmarshal([]byte(out), &doc); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	if !doc.SignedIn || doc.Approvals != 3 || len(doc.Volaries) != 2 || doc.Email != "vin@example.com" || doc.Control != url {
		t.Errorf("doc = %+v", doc)
	}
	if strings.Contains(out, testToken) {
		t.Fatal("token in status output")
	}
}

func TestVolarySelection(t *testing.T) {
	f, url := setup(t)
	signIn(t, url)
	c, _ := newClient()
	if v, _ := pickVolary(c, ""); v != "only-one" {
		t.Errorf("only one: got %q", v)
	}
	f.volaries = []volary{{Name: "a"}, {Name: "b"}}
	if _, err := pickVolary(c, ""); err == nil || !strings.Contains(err.Error(), "volent use") {
		t.Errorf("two volaries: err = %v", err)
	}
	if _, err := capture(t, func() error { return cmdUse([]string{"b"}) }); err != nil {
		t.Fatal(err)
	}
	if v, _ := pickVolary(c, ""); v != "b" {
		t.Errorf("after use: got %q", v)
	}
	flag, rest := takeVolary([]string{"approvals", "--volary", "a", "x"})
	if v, _ := pickVolary(c, flag); v != "a" || strings.Join(rest, " ") != "approvals x" {
		t.Errorf("flag: got %q rest %v", v, rest)
	}
	if err := cmdUse([]string{"nope"}); err == nil {
		t.Error("use of an unknown volary succeeded")
	}
}

func TestApproveBindsShownFingerprint(t *testing.T) {
	f, url := setup(t)
	signIn(t, url)
	sha := strings.Repeat("ab", 32)
	f.approvals = []approval{{ID: "triage:7", Agent: "triage", SHA: sha, Artifact: "{}", Verified: true}}
	if _, err := capture(t, func() error { return cmdDecide("approved", []string{"triage:7"}) }); err != nil {
		t.Fatal(err)
	}
	if f.decided["sha"] != sha || f.decided["agent"] != "triage" || f.decided["decision"] != "approved" || f.decided["volary"] != "only-one" {
		t.Errorf("decided = %v", f.decided)
	}
	// a gate whose text doesn't match its fingerprint is never approved
	f.decided = nil
	f.approvals[0].Verified = false
	if _, err := capture(t, func() error { return cmdDecide("approved", []string{"triage"}) }); err == nil || f.decided != nil {
		t.Error("approved a gate that does not match its fingerprint")
	}
	// but it can still be denied
	if _, err := capture(t, func() error { return cmdDecide("rejected", []string{"triage"}) }); err != nil || f.decided["decision"] != "rejected" {
		t.Errorf("deny: %v %v", err, f.decided)
	}
	if err := cmdDecide("approved", []string{"other"}); err == nil {
		t.Error("approved an agent that is not waiting")
	}
}

func TestRecordVerify(t *testing.T) {
	f, url := setup(t)
	signIn(t, url)
	nonce := newNonce()
	good := signedRecord(f.key, nonce, "")
	if _, err := verifyRecord(good, nonce); err != nil {
		t.Fatalf("good record refused: %v", err)
	}
	// a changed payload
	var env map[string]any
	json.Unmarshal(good, &env)
	p, _ := base64.StdEncoding.DecodeString(env["payload"].(string))
	p[len(p)-3] ^= 1
	env["payload"] = base64.StdEncoding.EncodeToString(p)
	bad, _ := json.Marshal(env)
	if _, err := verifyRecord(bad, nonce); err == nil || !strings.Contains(err.Error(), "DOES NOT VERIFY") {
		t.Errorf("bad signature: %v", err)
	}
	if _, err := verifyRecord(good, newNonce()); err == nil || !strings.Contains(err.Error(), "CHALLENGE") {
		t.Errorf("wrong nonce: %v", err)
	}
	other := signedRecord(f.key, nonce, strings.Repeat("00", 32))
	if _, err := verifyRecord(other, nonce); err == nil || !strings.Contains(err.Error(), "OTHER THAN") {
		t.Errorf("node id mismatch: %v", err)
	}
	// trust on first use, refusal on change
	if first, err := checkNode("v1", "aa"); !first || err != nil {
		t.Errorf("first: %v %v", first, err)
	}
	if first, err := checkNode("v1", "aa"); first || err != nil {
		t.Errorf("same: %v %v", first, err)
	}
	if _, err := checkNode("v1", "bb"); err == nil || !strings.Contains(err.Error(), "CHANGED") {
		t.Errorf("changed: %v", err)
	}
	// get end to end: fetch, save exact bytes, verify, remember
	dir := t.TempDir()
	out := filepath.Join(dir, "r.json")
	if o, err := capture(t, func() error { return cmdRecord([]string{"get", "-o", out}) }); err != nil {
		t.Fatalf("record get: %v\n%s", err, o)
	}
	if _, err := capture(t, func() error { return cmdRecord([]string{"verify", out, "--volary", "only-one"}) }); err != nil {
		t.Fatalf("record verify of the saved file: %v", err)
	}
	// a different key for the same volary is refused
	_, f.key, _ = ed25519.GenerateKey(rand.Reader)
	if _, err := capture(t, func() error { return cmdRecord([]string{"get", "-o", out}) }); err == nil {
		t.Error("a changed volary key was accepted")
	}
}

func TestModelKeyOnlyInBody(t *testing.T) {
	f, url := setup(t)
	signIn(t, url)
	const key = "sk-ant-test-SECRET-never-shown"
	if s, _ := readSecretLine(strings.NewReader(key + "\r\nrest")); s != key {
		t.Errorf("readSecretLine = %q", s)
	}
	r, w, _ := os.Pipe()
	w.WriteString(key + "\n")
	w.Close()
	old := os.Stdin
	os.Stdin = r
	defer func() { os.Stdin = old }()
	out, err := capture(t, func() error { return cmdModel([]string{"set", "anthropic", "claude-sonnet-5-5"}) })
	if err != nil {
		t.Fatalf("%v\n%s", err, out)
	}
	if f.model["api_key"] != key || f.model["provider"] != "anthropic" || f.model["model"] != "claude-sonnet-5-5" {
		t.Errorf("sent %v", f.model)
	}
	if strings.Contains(out, key) {
		t.Fatal("the key was printed")
	}
	for _, a := range os.Args {
		if strings.Contains(a, key) {
			t.Fatal("the key is in argv")
		}
	}
}

func TestAgentWithoutWordsKeepsLoginItemWorking(t *testing.T) {
	// The 0.1 login item runs "volent agent" with no terminal; under go test
	// stdin is not a terminal either, so this must be the link service path.
	if stdinTerminal() {
		t.Skip("stdin is a terminal")
	}
	t.Setenv("XDG_STATE_HOME", t.TempDir())
	t.Setenv("HOME", t.TempDir())
	out, err := capture(t, func() error { return cmdAgent(nil) })
	if err != nil || !strings.Contains(out, "not linked") {
		t.Errorf("cmdAgent = %v %q", err, out)
	}
}
