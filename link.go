package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// Linking puts this machine in your fleet at app.volent.dev. The volary stays
// here; Control only shows and steers it. This machine connects OUT (an HTTPS
// long poll); nothing ever connects in. It is the same protocol as the
// Omarchy plugin: /api/link/start, /api/link/collect, /api/machine/poll,
// /api/machine/reply.

var controlURL = envOr("VOLENT_CONTROL_URL", "https://app.volent.dev")

var (
	reControl  = regexp.MustCompile(`^(https://[A-Za-z0-9.-]+(:[0-9]+)?|http://(127\.0\.0\.1|localhost):[0-9]+)$`)
	reUserCode = regexp.MustCompile(`^[A-Z0-9]{4}-[A-Z0-9]{4}$`)
	reAPIPath  = regexp.MustCompile(`^/v1/[A-Za-z0-9/_.~%-]*(\?[A-Za-z0-9=&_.~%+,:-]*)?$`)
	reHdrVal   = regexp.MustCompile(`^[A-Za-z0-9 /.+=;_,-]{1,200}$`)
)

func linkFile() string { return filepath.Join(getDirs().Root, "link") }

func linked() bool {
	st, err := os.Stat(linkFile())
	return err == nil && st.Size() > 0
}

func cpost(path string, body any, token string, timeout time.Duration) (int, []byte) {
	js, _ := json.Marshal(body)
	req, _ := http.NewRequest("POST", controlURL+path, bytes.NewReader(js))
	req.Header.Set("content-type", "application/json")
	if token != "" {
		req.Header.Set("authorization", "Bearer "+token)
	}
	c := &http.Client{Timeout: timeout, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := c.Do(req)
	if err != nil {
		return 0, nil
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	return resp.StatusCode, b
}

func openURL(u string) {
	if os.Getenv("VOLENT_NO_BROWSER") != "" {
		return
	}
	switch runtime.GOOS {
	case "darwin":
		exec.Command("open", u).Start()
	case "windows":
		exec.Command("rundll32", "url.dll,FileProtocolHandler", u).Start()
	default:
		if os.Getenv("WAYLAND_DISPLAY")+os.Getenv("DISPLAY") != "" {
			exec.Command("xdg-open", u).Start()
		}
	}
}

func cmdLink(args []string) error {
	if !reControl.MatchString(controlURL) {
		return errors.New("VOLENT_CONTROL_URL must be https:// (or http://127.0.0.1 for tests)")
	}
	if linked() {
		ok("this machine is already linked (volent unlink to undo)")
		return startAgent()
	}
	name, _ := os.Hostname()
	if name == "" {
		name = "my-machine"
	}
	// Signed in already: link with the sign-in, no second code.
	if done, err := linkSignedIn(name); done || err != nil {
		return err
	}
	code, b := cpost("/api/link/start", map[string]string{"machine": name}, "", 40*time.Second)
	if code == 404 {
		return errLinkNotOpen
	}
	if code != 200 {
		return fmt.Errorf("could not reach %s to link (HTTP %d). Try again later: volent link", controlURL, code)
	}
	var st struct {
		DeviceCode string `json:"device_code"`
		UserCode   string `json:"user_code"`
		VerifyURL  string `json:"verify_url"`
	}
	json.Unmarshal(b, &st)
	if !reUserCode.MatchString(st.UserCode) || !strings.HasPrefix(st.VerifyURL, controlURL+"/link/") {
		return fmt.Errorf("unexpected answer from %s", controlURL)
	}
	fmt.Println()
	fmt.Printf("  %s\n", bold("Link this machine to your free VOLENT account"))
	fmt.Printf("  %s\n\n", dim("See its status, start, stop and manage it from any browser. The volary keeps running here."))
	fmt.Printf("    1. Open   %s\n", teal(st.VerifyURL))
	fmt.Printf("    2. Sign up (free) or log in, then press \"Link this machine\".\n")
	fmt.Printf("    3. Check the page shows this code:  %s\n\n", bold(st.UserCode))
	wait("waiting for you (up to 15 minutes; Ctrl-C to skip, and run volent link later)...")
	openURL(st.VerifyURL)
	for i := 0; i < 300; i++ {
		time.Sleep(3 * time.Second)
		code, b := cpost("/api/link/collect", map[string]string{"device_code": st.DeviceCode}, "", 40*time.Second)
		switch code {
		case 200:
			var r struct {
				Token string `json:"token"`
				Host  string `json:"host"`
			}
			json.Unmarshal(b, &r)
			if r.Token == "" {
				return errors.New("Control answered without a token")
			}
			return saveLink(r.Token, r.Host)
		case 202, 0:
		default:
			return errors.New("the link code expired or was refused. Run volent link for a new one")
		}
	}
	return errors.New("no approval within 15 minutes. Run volent link when you are ready")
}

// linkSignedIn links this machine with the account sign-in (POST
// /api/v1/machines/link). done=false when there is no usable sign-in for
// this Control or Control does not offer it, so the browser code is used.
func linkSignedIn(machine string) (bool, error) {
	a := loadAccount()
	if a == nil || a.Control != controlURL {
		return false, nil
	}
	c := &client{base: a.Control, token: a.token}
	b, err := c.do("POST", "/api/v1/machines/link", map[string]string{"machine": machine})
	if err != nil {
		var ae *apiError
		if err == errSignedOut || (errors.As(err, &ae) && (ae.Status == 404 || ae.Status == 405)) {
			return false, nil
		}
		return true, err
	}
	var r struct {
		Token string `json:"token"`
		Host  string `json:"host"`
	}
	json.Unmarshal(b, &r)
	if r.Token == "" {
		return true, errors.New("your account service answered without a link token")
	}
	return true, saveLink(r.Token, r.Host)
}

func saveLink(token, host string) error {
	os.MkdirAll(getDirs().Root, 0o700)
	if err := writePrivate(linkFile(), token+"\n"); err != nil {
		return err
	}
	writePrivate(linkFile()+".url", controlURL+"\n")
	ok("linked as %s -- it shows in your fleet at %s", bold(host), controlURL)
	return startAgent()
}

func writePrivate(path, s string) error {
	tmp := path + ".new"
	if err := os.WriteFile(tmp, []byte(s), 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func cmdUnlink(args []string) error {
	stopAgent()
	os.Remove(linkFile())
	os.Remove(linkFile() + ".url")
	ok("unlinked: this machine no longer connects to your account (delete its volary there too)")
	return nil
}

func linkStatusLine() {
	if linked() {
		u, _ := os.ReadFile(linkFile() + ".url")
		fmt.Printf("  %s %s\n", teal("●"), "linked to "+strings.TrimSpace(string(u)))
	} else {
		fmt.Printf("  %s %s\n", dim("○"), "not linked -- volent link to manage it from any browser (free)")
	}
}

// --- the agent ------------------------------------------------------------------

type report struct {
	State    string `json:"state"`
	Image    string `json:"image"`
	Plugin   string `json:"plugin"`
	OS       string `json:"os"`
	Agents   *int   `json:"agents,omitempty"`
	UptimeMS *int64 `json:"uptime_ms,omitempty"`
	Used     *int64 `json:"used_bytes,omitempty"`
	Total    *int64 `json:"total_bytes,omitempty"`
}

func agentReport() report {
	r := report{State: "stopped", Plugin: "cli-" + version, OS: osName()}
	if nodePID() == 0 {
		return r
	}
	r.State = "starting"
	if code, b := health(nodePort()); code == 200 {
		var h healthDoc
		if json.Unmarshal(b, &h) == nil {
			r.State = "running"
			r.Agents, r.UptimeMS, r.Used, r.Total = &h.Agents, &h.UptimeMS, &h.Memory.Used, &h.Memory.Total
		}
	}
	if l, err := os.ReadFile(nodeFile("image-label")); err == nil {
		r.Image = strings.TrimSpace(string(l))
	}
	return r
}

type job struct {
	ID      string            `json:"id"`
	Kind    string            `json:"kind"`
	Method  string            `json:"method"`
	Path    string            `json:"path"`
	Headers map[string]string `json:"headers"`
	BodyB64 string            `json:"body_b64"`
}

func runJob(j job) map[string]any {
	switch j.Kind {
	case "up", "down":
		exe, _ := os.Executable()
		cmd := exec.Command(exe, j.Kind)
		cmd.Env = append(os.Environ(), "VOLENT_NO_FETCH=1", "VOLENT_NO_BROWSER=1", "NO_COLOR=1")
		out, err := cmd.CombinedOutput()
		return map[string]any{"ok": err == nil, "detail": jobDetail(string(out))}
	case "api":
		bad := func(status int, title string) map[string]any {
			return map[string]any{"status": status, "content_type": "application/json",
				"body_b64": base64.StdEncoding.EncodeToString([]byte(`{"title":"` + title + `"}`))}
		}
		switch j.Method {
		case "GET", "POST", "PUT", "PATCH", "DELETE":
		default:
			return bad(400, "refused by the machine")
		}
		if !reAPIPath.MatchString(j.Path) || strings.Contains(j.Path, "..") {
			return bad(400, "refused by the machine")
		}
		if nodePID() == 0 {
			return bad(503, "the volary is not running")
		}
		body, _ := base64.StdEncoding.DecodeString(j.BodyB64)
		req, _ := http.NewRequest(j.Method, fmt.Sprintf("http://127.0.0.1:%d%s", nodePort(), j.Path), bytes.NewReader(body))
		for k, v := range j.Headers {
			k = strings.ToLower(k)
			if (k == "content-type" || k == "idempotency-key" || k == "accept") && reHdrVal.MatchString(v) {
				req.Header.Set(k, v)
			}
		}
		tok, _ := os.ReadFile(nodeFile("api-token"))
		req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(tok)))
		resp, err := (&http.Client{Timeout: 20 * time.Second}).Do(req)
		if err != nil {
			return bad(502, "the volary did not answer")
		}
		defer resp.Body.Close()
		out, _ := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
		return map[string]any{"status": resp.StatusCode, "content_type": resp.Header.Get("content-type"),
			"body_b64": base64.StdEncoding.EncodeToString(out)}
	}
	return map[string]any{"ok": false, "detail": "unknown job"}
}

// jobDetail picks the line Control should show from an up/down run: the error
// if it failed, else the last outcome line (✓ ...), without its mark.
func jobDetail(out string) string {
	lines := strings.Split(strings.TrimSpace(out), "\n")
	pick := ""
	for i := len(lines) - 1; i >= 0 && pick == ""; i-- {
		l := strings.TrimSpace(lines[i])
		switch {
		case strings.HasPrefix(l, "volent:"):
			pick = strings.TrimSpace(strings.TrimPrefix(l, "volent:"))
		case strings.HasPrefix(l, "✓"):
			pick = l
		}
	}
	if pick == "" && len(lines) > 0 {
		pick = strings.TrimSpace(lines[len(lines)-1])
	}
	pick = strings.TrimSpace(strings.TrimLeft(pick, "✓✗! "))
	if len(pick) > 200 {
		pick = pick[:200]
	}
	return pick
}

func cmdAgent(args []string) error {
	if !linked() {
		// A clean exit, so a login service does not restart it in a loop.
		say("not linked; run volent link")
		removeLoginItem()
		return nil
	}
	if u, err := os.ReadFile(linkFile() + ".url"); err == nil {
		controlURL = strings.TrimSpace(string(u))
	}
	if !reControl.MatchString(controlURL) {
		return errors.New("bad Control URL in " + linkFile() + ".url")
	}
	// One agent per machine: a second one would answer Control's jobs too.
	unlock, err := takeNamedLock("agent.lock", "an agent is already running for this machine")
	if err != nil {
		say("%v", err)
		return nil
	}
	defer unlock()
	pidFile := filepath.Join(getDirs().Root, "agent.pid")
	os.WriteFile(pidFile, []byte(strconv.Itoa(os.Getpid())+"\n"), 0o600)
	defer os.Remove(pidFile)
	tb, _ := os.ReadFile(linkFile())
	token := strings.TrimSpace(string(tb))
	back := 5 * time.Second
	for {
		if !linked() { // volent unlink removed the token
			return nil
		}
		code, b := cpost("/api/machine/poll", agentReport(), token, 40*time.Second)
		switch code {
		case 200:
			back = 5 * time.Second
			var p struct {
				Jobs []job `json:"jobs"`
			}
			json.Unmarshal(b, &p)
			for _, j := range p.Jobs {
				r := runJob(j)
				r["id"] = j.ID
				cpost("/api/machine/reply", r, token, 20*time.Second)
			}
		case 401:
			say("this machine was unlinked from your account; stopping")
			os.Remove(linkFile())
			os.Remove(linkFile() + ".url")
			removeLoginItem()
			return nil
		default:
			time.Sleep(back)
			if back < time.Minute {
				back *= 2
			}
		}
	}
}

// --- setup: the one command an installer runs ------------------------------------

// errLinkNotOpen: the account service does not offer linking (yet).
var errLinkNotOpen = errors.New("linking this machine to an account is not open yet; try again later: volent link")

// cmdSetup is the first run. Hosted is the default: sign in. With --local
// (the legacy way) it fetches the image through Control, boots it here and
// offers to link it.
func cmdSetup(args []string) error {
	local := os.Getenv("VOLENT_LOCAL") != ""
	for _, a := range args {
		if a == "--local" {
			local = true
		}
	}
	if !local {
		return cmdLogin(nil)
	}
	if err := up(upOpts{}); err != nil {
		return err
	}
	if os.Getenv("VOLENT_NO_ACCOUNT") == "" && !linked() {
		if err := cmdLink(nil); err == errLinkNotOpen {
			fmt.Printf("\n  %s\n", dim("Seeing it from any browser with a free account is coming soon: volent link"))
		} else if err != nil {
			warn("%v", err)
		}
	} else if linked() {
		startAgent()
	}
	fmt.Println()
	fmt.Printf("  %s\n", dim("Want it on even when this computer is off, with nothing to install?"))
	fmt.Printf("  %s\n\n", dim("Sign in and VOLENT hosts it for you: volent login"))
	return nil
}
