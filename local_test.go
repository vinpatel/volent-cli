package main

import (
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
)

// fakeLocal stands in for the control API of a volary on this computer
// (runtime control_api: /v1/agents, /v1/agents/{name}/trigger, .../journal).
type fakeLocal struct {
	mu     sync.Mutex
	token  string
	agents map[string][]byte
	calls  []string
}

var reManifestName = regexp.MustCompile(`(?m)^metadata:\n  name: '([^']+)'`)

func (f *fakeLocal) handler(t *testing.T) http.Handler {
	return http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.calls = append(f.calls, r.Method+" "+r.URL.Path)
		if r.Header.Get("Authorization") != "Bearer "+f.token {
			rw.WriteHeader(401)
			return
		}
		parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/v1/agents"), "/")
		switch {
		case r.Method == "POST" && r.URL.Path == "/v1/agents":
			b, _ := io.ReadAll(r.Body)
			mm := reManifestName.FindSubmatch(b)
			if mm == nil || !strings.HasPrefix(string(b), "apiVersion: 'volent/v1'\nkind: 'Agent'\n") {
				rw.WriteHeader(422)
				rw.Write([]byte(`{"code":"invalid_manifest","title":"The manifest was rejected","detail":"1 field(s) were rejected","details":{"errors":[{"field":"name","message":"is required"}]}}`))
				return
			}
			name := string(mm[1])
			if old, ok := f.agents[name]; ok && string(old) != string(b) {
				rw.WriteHeader(409)
				rw.Write([]byte(`{"code":"already_exists","detail":"an agent named ` + name + ` already exists"}`))
				return
			}
			f.agents[name] = b
			rw.WriteHeader(201)
			json.NewEncoder(rw).Encode(map[string]any{"name": name, "status": "idle", "step": 0})
		case r.Method == "GET" && r.URL.Path == "/v1/agents":
			items := []map[string]any{}
			for n := range f.agents {
				items = append(items, map[string]any{"name": n, "status": "idle"})
			}
			json.NewEncoder(rw).Encode(map[string]any{"items": items, "next_cursor": nil})
		case r.Method == "DELETE" && len(parts) == 2:
			if _, ok := f.agents[parts[1]]; !ok {
				rw.WriteHeader(404)
				rw.Write([]byte(`{"code":"not_found","detail":"no agent named ` + parts[1] + `"}`))
				return
			}
			delete(f.agents, parts[1])
			rw.WriteHeader(204)
		case r.Method == "POST" && len(parts) == 3 && parts[2] == "trigger":
			if _, ok := f.agents[parts[1]]; !ok {
				rw.WriteHeader(404)
				rw.Write([]byte(`{"code":"not_found","detail":"no agent named ` + parts[1] + `"}`))
				return
			}
			rw.WriteHeader(202)
			json.NewEncoder(rw).Encode(map[string]any{"name": parts[1], "status": "planning", "step": 1})
		case r.Method == "GET" && len(parts) == 3 && parts[2] == "journal":
			json.NewEncoder(rw).Encode(map[string]any{"items": []map[string]any{
				{"step": 1, "status": "planning", "at": "2026-12-26T10:00:00Z", "meta": map[string]any{"event": "trigger"}}}})
		default:
			rw.WriteHeader(404)
		}
	})
}

// localWorld: an empty HOME and config, no account anywhere, a local volary
// listening, and any account code or Control call failing the test.
func localWorld(t *testing.T, running bool) *fakeLocal {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(home, ".config"))
	t.Setenv("XDG_STATE_HOME", filepath.Join(home, ".local", "state"))
	t.Setenv("XDG_DATA_HOME", filepath.Join(home, ".local", "share"))
	t.Setenv("VOLENT_CONFIG_DIR", filepath.Join(home, ".config", "volent"))
	t.Setenv("NO_COLOR", "1")
	ctl := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		t.Errorf("the account service was called: %s %s", r.Method, r.URL.Path)
		rw.WriteHeader(500)
	}))
	t.Cleanup(ctl.Close)
	t.Setenv("VOLENT_CONTROL_URL", ctl.URL)
	oldHook, oldRun := accountHook, localRunning
	accountHook = func() { t.Helper(); t.Error("account code was entered on the local path") }
	localRunning = func() bool { return running }
	t.Cleanup(func() { accountHook, localRunning = oldHook, oldRun })

	f := &fakeLocal{token: "local-api-token-0123", agents: map[string][]byte{}}
	srv := httptest.NewServer(f.handler(t))
	t.Cleanup(srv.Close)
	u, _ := url.Parse(srv.URL)
	os.MkdirAll(getDirs().Node, 0o700)
	os.WriteFile(nodeFile("port"), []byte(u.Port()+"\n"), 0o600)
	os.WriteFile(nodeFile("api-token"), []byte(f.token+"\n"), 0o600)
	return f
}

func writeAgent(t *testing.T, body string) string {
	p := filepath.Join(t.TempDir(), "agent.json")
	os.WriteFile(p, []byte(body), 0o600)
	return p
}

func TestLocalAgentFlowNeedsNoAccount(t *testing.T) {
	for _, mode := range []string{"--local", "auto"} {
		t.Run(mode, func(t *testing.T) {
			f := localWorld(t, true)
			extra := []string{}
			if mode == "--local" {
				extra = []string{"--local"}
			}
			file := writeAgent(t, `{"name":"hello","instructions":"say hi"}`)
			steps := [][]string{
				append([]string{"apply", file}, extra...),
				append([]string{"ls"}, extra...),
				append([]string{"run", "hello"}, extra...),
			}
			for _, s := range steps {
				out, err := capture(t, func() error { return cmdHostedAgent(s) })
				if err != nil {
					t.Fatalf("agent %v: %v\n%s", s, err, out)
				}
				if strings.Contains(out, "login") || strings.Contains(out, "sign") {
					t.Errorf("agent %v asked for an account:\n%s", s, out)
				}
			}
			out, err := capture(t, func() error { return cmdRun(append([]string{"logs", "hello"}, extra...)) })
			if err != nil || !strings.Contains(out, "a run was started") {
				t.Fatalf("run logs: %v\n%s", err, out)
			}
			want := []string{"POST /v1/agents", "GET /v1/agents", "POST /v1/agents/hello/trigger", "GET /v1/agents/hello/journal"}
			if strings.Join(f.calls, ",") != strings.Join(want, ",") {
				t.Errorf("calls = %v, want %v", f.calls, want)
			}
			if _, err := os.Stat(cfgFile("token")); err == nil {
				t.Error("a sign-in token file appeared")
			}
		})
	}
}

func TestLocalReplaceAndRemove(t *testing.T) {
	f := localWorld(t, true)
	capture(t, func() error {
		return cmdHostedAgent([]string{"apply", writeAgent(t, `{"name":"a","instructions":"one"}`), "--local"})
	})
	if _, err := capture(t, func() error {
		return cmdHostedAgent([]string{"apply", writeAgent(t, `{"name":"a","instructions":"two"}`), "--replace", "--local"})
	}); err != nil {
		t.Fatalf("replace: %v", err)
	}
	if !strings.Contains(string(f.agents["a"]), `instructions: "two"`) {
		t.Errorf("agent = %s", f.agents["a"])
	}
	if _, err := capture(t, func() error { return cmdHostedAgent([]string{"rm", "a", "--local"}) }); err != nil || len(f.agents) != 0 {
		t.Fatalf("rm: %v %v", err, f.agents)
	}
}

func TestLocalInvalidAgentShowsFields(t *testing.T) {
	localWorld(t, true)
	_, err := capture(t, func() error { return cmdHostedAgent([]string{"apply", writeAgent(t, `{"x":1}`), "--local"}) })
	if err == nil || !strings.Contains(err.Error(), "name: is required") {
		t.Fatalf("err = %v", err)
	}
}

func TestLocalNotRunningSaysUpNotLogin(t *testing.T) {
	localWorld(t, false)
	_, err := capture(t, func() error { return cmdHostedAgent([]string{"ls", "--local"}) })
	if err != errNoLocal || strings.Contains(err.Error(), "login") {
		t.Fatalf("err = %v", err)
	}
}

func TestLocalHostedOnlyCommandsSaySo(t *testing.T) {
	localWorld(t, true)
	for _, c := range []func() error{
		func() error { return cmdHostedAgent([]string{"stop", "x", "--local"}) },
		func() error { return cmdApprovals([]string{"--local"}) },
		func() error { return cmdModel([]string{"show", "--local"}) },
	} {
		_, err := capture(t, c)
		if err == nil || !strings.Contains(err.Error(), "hosted volary") {
			t.Errorf("err = %v", err)
		}
	}
}

func TestUseLocalNeedsNoAccount(t *testing.T) {
	f := localWorld(t, true)
	if _, err := capture(t, func() error { return cmdUse([]string{"local"}) }); err != nil {
		t.Fatal(err)
	}
	if _, err := capture(t, func() error { return cmdHostedAgent([]string{"ls"}) }); err != nil || len(f.calls) != 1 {
		t.Fatalf("ls after use local: %v %v", err, f.calls)
	}
}

// Hosted targets keep needing the sign-in.
func TestHostedTargetStillNeedsLogin(t *testing.T) {
	setup(t)
	old := localRunning
	localRunning = func() bool { return false }
	t.Cleanup(func() { localRunning = old })
	_, err := capture(t, func() error { return cmdHostedAgent([]string{"ls", "--volary", "only-one"}) })
	if err != errSignedOut {
		t.Fatalf("err = %v, want the sign-in message", err)
	}
}

func TestFirmwareFindsUbuntu4M(t *testing.T) {
	root := t.TempDir()
	old := fwSysRoot
	fwSysRoot = root
	t.Cleanup(func() { fwSysRoot = old })
	d := filepath.Join(root, "usr", "share", "OVMF")
	os.MkdirAll(d, 0o755)
	os.WriteFile(filepath.Join(d, "OVMF_CODE_4M.fd"), []byte("c"), 0o644)
	os.WriteFile(filepath.Join(d, "OVMF_VARS_4M.fd"), []byte("v"), 0o644)
	code, vars, err := findFirmware(filepath.Join(root, "nowhere", "bin", "qemu-system-x86_64"))
	if err != nil || code != filepath.Join(d, "OVMF_CODE_4M.fd") || vars != filepath.Join(d, "OVMF_VARS_4M.fd") {
		t.Fatalf("got %q %q %v", code, vars, err)
	}
}

// --- fetch: the public release is a fallback, verified exactly as strictly ----

type release struct {
	srv          *httptest.Server
	badSig, junk bool
	tamper       bool
	gone         bool
	served       []string
}

func newRelease(t *testing.T, w *imageWorld) *release {
	r := &release{}
	disk := w.disk
	sum := sha256.Sum256(disk)
	man := "VOLENT-IMAGE/1\nproduct=VOLENT\nversion=1.0.0\nchannel=dev\nsb_key_provenance=dev-only test\n" +
		"raw_name=volent-r.raw\nraw_bytes=999\nraw_sha256=" + strings.Repeat("0", 64) + "\nqcow2_sha256=" + hex.EncodeToString(sum[:]) + "\n"
	sig := base64.StdEncoding.EncodeToString(ed25519.Sign(w.key, []byte(man)))
	r.srv = httptest.NewTLSServer(http.HandlerFunc(func(rw http.ResponseWriter, q *http.Request) {
		r.served = append(r.served, q.URL.Path)
		if r.gone {
			rw.WriteHeader(404)
			return
		}
		switch strings.TrimPrefix(q.URL.Path, "/rel/") {
		case "PREVIEW":
			rw.Write([]byte("volent-r\n"))
		case "volent-r.manifest":
			if r.badSig {
				rw.Write([]byte(man + "extra=1\n"))
				return
			}
			rw.Write([]byte(man))
		case "volent-r.manifest.sig":
			rw.Write([]byte(sig))
		case "volent-r.qcow2":
			b := disk
			if r.tamper {
				b = append([]byte("X"), disk[1:]...)
			}
			rw.Header().Set("Content-Length", strconv.Itoa(len(b)))
			rw.Write(b)
		default:
			rw.WriteHeader(404)
		}
	}))
	t.Cleanup(r.srv.Close)
	old := previewURL
	previewURL = r.srv.URL + "/rel"
	t.Cleanup(func() { previewURL = old })
	return r
}

func TestFetchFallsBackToVerifiedRelease(t *testing.T) {
	w := newImageWorld(t)
	w.noOffer = true
	newRelease(t, w)
	out, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err != nil {
		t.Fatalf("fetch: %v\n%s", err, out)
	}
	if !strings.Contains(out, "signature verifies") {
		t.Errorf("no signature check shown:\n%s", out)
	}
	man, err := findManifest(getDirs().Images)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := capture(t, func() error { _, err := verifyImage(man); return err }); err != nil {
		t.Fatalf("kept image does not verify: %v", err)
	}
}

func TestFetchReleaseBadSignatureRefused(t *testing.T) {
	w := newImageWorld(t)
	w.noOffer = true
	r := newRelease(t, w)
	r.badSig = true
	_, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err == nil || !strings.Contains(err.Error(), "SIGNATURE DOES NOT VERIFY") {
		t.Fatalf("err = %v", err)
	}
	for _, p := range r.served {
		if strings.HasSuffix(p, ".qcow2") {
			t.Error("downloaded a disk for an unverified manifest")
		}
	}
	if _, err := findManifest(getDirs().Images); err == nil {
		t.Error("kept something after a refusal")
	}
}

func TestFetchReleaseBadDiskRefused(t *testing.T) {
	w := newImageWorld(t)
	w.noOffer = true
	r := newRelease(t, w)
	r.tamper = true
	_, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err == nil || !strings.Contains(err.Error(), "DOES NOT MATCH") {
		t.Fatalf("err = %v", err)
	}
	if _, err := findManifest(getDirs().Images); err == nil {
		t.Error("kept a disk that does not match")
	}
}

func TestFetchNoVerifiedSourceIsClear(t *testing.T) {
	w := newImageWorld(t)
	w.noOffer = true
	r := newRelease(t, w)
	r.gone = true
	_, err := capture(t, func() error { _, err := fetchImage(); return err })
	if err == nil || !strings.Contains(err.Error(), "no verified VOLENT image is available") {
		t.Fatalf("err = %v", err)
	}
}

// A blocked account is a decision, not an outage: no fallback.
func TestFetchBlockedDoesNotFallBack(t *testing.T) {
	w := newImageWorld(t)
	w.blocked = true
	r := newRelease(t, w)
	capture(t, func() error { _, err := fetchImage(); return err })
	if len(r.served) != 0 {
		t.Errorf("asked the release after a block: %v", r.served)
	}
}

func TestLocalManifestYAML(t *testing.T) {
	y, name, err := localManifest([]byte(`{"name":"inbox","instructions":"Read \"mail\".\nReply.","provider":"openai","model":"gpt-x",
		"tools":[{"name":"post_reply","url":"https://api.example.com/r","method":"POST","needs_approval":true}],"max_tokens_per_day":5000}`))
	if err != nil || name != "inbox" {
		t.Fatal(err, name)
	}
	want := `apiVersion: 'volent/v1'
kind: 'Agent'
metadata:
  name: 'inbox'
spec:
  class: 'worker'
  model:
    provider: 'openai'
    name: 'gpt-x'
    budget:
      max_tokens_per_day: 5000
  instructions: "Read \"mail\".\nReply."
  tools:
    - name: 'post_reply'
      kind: 'http'
      request:
        method: 'POST'
        url: 'https://api.example.com/r'
      capability: 'post-reply'
  triggers:
    - kind: 'webhook'
  state:
    retention_days: 30
  approval:
    required_for:
      - 'tool:post_reply'
`
	if string(y) != want {
		t.Errorf("got:\n%s\nwant:\n%s", y, want)
	}
	// A file that is already a manifest keeps its own fields.
	y, name, err = localManifest([]byte(`{"apiVersion":"volent/v1","kind":"Agent","metadata":{"name":"m"},"spec":{"class":"worker","model":{"provider":"p","name":"n"}}}`))
	if err != nil || name != "m" || !strings.Contains(string(y), "spec:\n  class: 'worker'\n  model:\n    name: 'n'\n    provider: 'p'\n") {
		t.Errorf("manifest passthrough: %v %q\n%s", err, name, y)
	}
}
