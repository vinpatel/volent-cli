package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Your VOLENT account: the sign-in `volent login` makes, kept in your own
// config folder and shared with the Omarchy plugin (client-handoff.md 1.9):
//
//	<config>/volent/token    the bearer token, one line (0600)
//	<config>/volent/control  the Control address it belongs to
//	<config>/volent/account  email<TAB>org<TAB>role<TAB>expires_at
//	<config>/volent/volary   the volary picked with `volent use`
//	<config>/volent/nodes    signing identities seen per volary (record verify)
//
// The token is only ever sent in a request header, in this process. It is
// never printed, never put on a command line, never in the environment.

const defaultControl = "https://app.volent.dev"

func configDir() string {
	if v := os.Getenv("VOLENT_CONFIG_DIR"); v != "" {
		return v
	}
	base, err := os.UserConfigDir()
	if err != nil || base == "" {
		home, _ := os.UserHomeDir()
		base = filepath.Join(home, ".config")
	}
	return filepath.Join(base, "volent")
}

func cfgFile(name string) string { return filepath.Join(configDir(), name) }

func readCfg(name string) string {
	b, err := os.ReadFile(cfgFile(name))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

// writeCfg writes one file atomically, 0600, in a 0700 folder.
func writeCfg(name, content string) error {
	dir := configDir()
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	os.Chmod(dir, 0o700)
	f, err := os.CreateTemp(dir, "."+name+".*")
	if err != nil {
		return err
	}
	tmp := f.Name()
	if err := f.Chmod(0o600); err != nil {
		f.Close()
		os.Remove(tmp)
		return err
	}
	if _, err := f.WriteString(content + "\n"); err != nil {
		f.Close()
		os.Remove(tmp)
		return err
	}
	if err := f.Close(); err != nil {
		os.Remove(tmp)
		return err
	}
	return os.Rename(tmp, filepath.Join(dir, name))
}

type account struct {
	Control string
	Email   string
	Org     string
	Role    string
	Expires string
	token   string // never printed
}

func loadAccount() *account {
	accountHook()
	tok := readCfg("token")
	ctl := readCfg("control")
	if tok == "" || ctl == "" {
		return nil
	}
	a := &account{Control: ctl, token: tok}
	f := strings.Split(readCfg("account"), "\t")
	for i, p := range []*string{&a.Email, &a.Org, &a.Role, &a.Expires} {
		if i < len(f) {
			*p = f[i]
		}
	}
	return a
}

func forgetAccount() {
	for _, n := range []string{"token", "control", "account", "volary"} {
		os.Remove(cfgFile(n))
	}
}

// hostedBase is where hosted commands go: VOLENT_CONTROL_URL if set, else
// the address the sign-in belongs to, else app.volent.dev.
func hostedBase(a *account) string {
	if v := os.Getenv("VOLENT_CONTROL_URL"); v != "" {
		return strings.TrimRight(v, "/")
	}
	if a != nil {
		return a.Control
	}
	return defaultControl
}

func checkBase(base string) error {
	if !reControl.MatchString(base) {
		return errors.New("VOLENT_CONTROL_URL must be https:// (or http://localhost / http://127.0.0.1 with a port, for a local test Control)")
	}
	return nil
}

var errSignedOut = errors.New("you are not signed in (or your sign-in expired or was revoked). Sign in with: volent login")

// apiError is a refusal from Control, in its own plain words.
type apiError struct {
	Status int
	Code   string
	Msg    string
	Body   []byte
}

func (e *apiError) Error() string {
	if e.Msg != "" {
		return e.Msg
	}
	switch e.Status {
	case 0:
		return "could not reach your VOLENT account service. Check your connection and try again."
	case 403:
		return "your role in this organisation can't do that. Ask an admin."
	case 404:
		return "not found in your organisation."
	case 429:
		return "too many requests; wait a moment and try again."
	}
	return fmt.Sprintf("your VOLENT account service answered HTTP %d", e.Status)
}

var apic = &http.Client{
	Timeout: 60 * time.Second,
	// Never follow a redirect: the token must only go where it was made for.
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

// client talks to Control for one signed-in account.
type client struct {
	base  string
	token string
	local bool // the volary on this computer, with its own API token; no account
}

// accountHook runs whenever account code is entered (tests use it to prove
// the local path never reaches the account).
var accountHook = func() {}

func newClient() (*client, error) {
	accountHook()
	a := loadAccount()
	if a == nil {
		return nil, errSignedOut
	}
	base := hostedBase(a)
	if err := checkBase(base); err != nil {
		return nil, err
	}
	if base != a.Control {
		return nil, fmt.Errorf("you are signed in to %s, not %s. Sign in there with: volent login", a.Control, base)
	}
	return &client{base: base, token: a.token}, nil
}

// do sends one call. body may be nil, []byte (sent as is) or anything JSON.
// A 2xx answer returns its bytes; anything else an *apiError (401 = errSignedOut).
func (c *client) do(method, path string, body any) ([]byte, error) {
	var rd io.Reader
	ctype := ""
	switch b := body.(type) {
	case nil:
	case []byte:
		rd, ctype = bytes.NewReader(b), "application/json"
	default:
		js, err := json.Marshal(b)
		if err != nil {
			return nil, err
		}
		rd, ctype = bytes.NewReader(js), "application/json"
	}
	if c.local {
		lp, err := localPath(method, path)
		if err != nil {
			return nil, err
		}
		path = lp
	}
	req, err := http.NewRequest(method, c.base+path, rd)
	if err != nil {
		return nil, err
	}
	if ctype != "" {
		req.Header.Set("Content-Type", ctype)
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", userAgent())
	if c.token != "" {
		req.Header.Set("Authorization", "Bearer "+c.token)
	}
	resp, err := apic.Do(req)
	if err != nil {
		if c.local {
			return nil, errors.New("could not reach the volary on this computer (volent status --local)")
		}
		return nil, &apiError{Status: 0}
	}
	defer resp.Body.Close()
	out, _ := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if resp.StatusCode >= 200 && resp.StatusCode < 300 {
		return out, nil
	}
	if resp.StatusCode == 401 && c.local {
		return nil, errors.New("the volary on this computer refused its API token; restart it: volent down && volent up --local")
	}
	if resp.StatusCode == 401 && c.token != "" {
		return nil, errSignedOut
	}
	e := &apiError{Status: resp.StatusCode, Body: out}
	var p struct {
		Error  string `json:"error"`
		Code   string `json:"code"`
		Detail string `json:"detail"` // the volary's own problem documents
		Title  string `json:"title"`
	}
	if json.Unmarshal(out, &p) == nil {
		e.Msg, e.Code = p.Error, p.Code
		if e.Msg == "" && c.local {
			e.Msg = p.Detail
			if e.Msg == "" {
				e.Msg = p.Title
			}
		}
	}
	if resp.StatusCode == 429 && e.Msg == "" {
		if ra := resp.Header.Get("Retry-After"); ra != "" {
			e.Msg = "too many requests; try again in " + ra + " s."
		}
	}
	return nil, e
}

func (c *client) getJSON(path string, v any) error {
	b, err := c.do("GET", path, nil)
	if err != nil {
		return err
	}
	return json.Unmarshal(b, v)
}

func seg(s string) string { return url.PathEscape(s) }

// --- volaries --------------------------------------------------------------------

type volary struct {
	Name      string `json:"name"`
	State     string `json:"state"`
	Where     string `json:"where"`
	Online    bool   `json:"online"`
	Size      string `json:"size"`
	Image     string `json:"image"`
	Approvals int    `json:"approvals_waiting"`
	Model     *struct {
		Provider string `json:"provider"`
		Name     string `json:"name"`
	} `json:"model"`
	URL string `json:"url"`
}

func (c *client) volaries() ([]volary, error) {
	var r struct {
		Items []volary `json:"items"`
	}
	if err := c.getJSON("/api/v1/volaries", &r); err != nil {
		return nil, err
	}
	return r.Items, nil
}

// takeVolary removes --volary NAME / -V NAME / --volary=NAME from args.
func takeVolary(args []string) (string, []string) {
	var name string
	var rest []string
	for i := 0; i < len(args); i++ {
		a := args[i]
		switch {
		case (a == "--volary" || a == "-V") && i+1 < len(args):
			name = args[i+1]
			i++
		case strings.HasPrefix(a, "--volary="):
			name = strings.TrimPrefix(a, "--volary=")
		default:
			rest = append(rest, a)
		}
	}
	return name, rest
}

// pickVolary: the flag, else `volent use`, else the only one there is.
func pickVolary(c *client, flag string) (string, error) {
	if flag != "" {
		return flag, nil
	}
	if v := readCfg("volary"); v != "" {
		return v, nil
	}
	vs, err := c.volaries()
	if err != nil {
		return "", err
	}
	switch len(vs) {
	case 0:
		return "", fmt.Errorf("your organisation has no volary yet. Make one at %s", c.base)
	case 1:
		return vs[0].Name, nil
	}
	names := make([]string, len(vs))
	for i, v := range vs {
		names[i] = v.Name
	}
	return "", fmt.Errorf("you have %d volaries (%s). Pick one: volent use <name>, or add --volary <name>", len(vs), strings.Join(names, ", "))
}

func vpath(v, rest string) string { return "/api/v1/volaries/" + seg(v) + rest }
