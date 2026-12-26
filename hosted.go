package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"time"
)

// The hosted commands: your volaries live at VOLENT, and this program steers
// them through your account (client-handoff.md, section 1).

// loginTick is one second of the server's poll interval (tests shorten it).
var loginTick = time.Second

func cmdLogin(args []string) error {
	base := hostedBase(nil)
	if err := checkBase(base); err != nil {
		return err
	}
	if a := loadAccount(); a != nil && a.Control == base {
		c := &client{base: base, token: a.token}
		if _, err := c.do("GET", "/api/v1/me", nil); err == nil {
			ok("already signed in as %s (%s). Sign out first with: volent logout", bold(a.Email), a.Org)
			return nil
		}
	}
	machine, _ := os.Hostname()
	if machine == "" {
		machine = "my-computer"
	}
	anon := &client{base: base}
	b, err := anon.do("POST", "/api/login/start", map[string]string{"client": "volent " + version, "machine": machine})
	if err != nil {
		var ae *apiError
		if errors.As(err, &ae) && ae.Status == 404 {
			return errors.New("signing in from the command line is not open yet at " + base + ". Try again later")
		}
		return err
	}
	var st struct {
		DeviceCode string `json:"device_code"`
		UserCode   string `json:"user_code"`
		VerifyURL  string `json:"verify_url"`
		Interval   int    `json:"interval"`
		ExpiresIn  int    `json:"expires_in"`
	}
	json.Unmarshal(b, &st)
	if st.DeviceCode == "" || !reUserCode.MatchString(st.UserCode) || !strings.HasPrefix(st.VerifyURL, base+"/") {
		return fmt.Errorf("unexpected answer from %s", base)
	}
	if st.Interval < 1 || st.Interval > 30 {
		st.Interval = 3
	}
	if st.ExpiresIn < 30 || st.ExpiresIn > 3600 {
		st.ExpiresIn = 900
	}
	fmt.Println()
	fmt.Printf("  %s  %s\n\n", bold("V O L E N T"), dim("sign in"))
	fmt.Printf("    1. Open   %s\n", teal(st.VerifyURL))
	fmt.Printf("    2. Sign up (free) or log in.\n")
	fmt.Printf("    3. Check the page shows this code, then press Sign in:  %s\n\n", bold(st.UserCode))
	wait("waiting for you (Ctrl-C to stop)...")
	openURL(st.VerifyURL)
	deadline := time.Now().Add(time.Duration(st.ExpiresIn) * time.Second)
	for time.Now().Before(deadline) {
		time.Sleep(time.Duration(st.Interval) * loginTick)
		b, err := anon.do("POST", "/api/login/collect", map[string]string{"device_code": st.DeviceCode})
		if err == nil {
			var r struct {
				Status  string `json:"status"`
				Token   string `json:"token"`
				Expires string `json:"expires_at"`
				Email   string `json:"email"`
				Role    string `json:"role"`
				Org     struct {
					Name string `json:"name"`
				} `json:"org"`
			}
			json.Unmarshal(b, &r)
			if r.Status == "pending" {
				continue
			}
			if r.Token == "" {
				return errors.New("your account service answered without a sign-in token; try again: volent login")
			}
			if err := saveSignIn(base, r.Token, r.Email, r.Org.Name, r.Role, r.Expires); err != nil {
				return err
			}
			ok("signed in as %s (%s)", bold(r.Email), r.Org.Name)
			fmt.Printf("  %s\n", dim("Next: volent status"))
			return nil
		}
		var ae *apiError
		if errors.As(err, &ae) {
			switch {
			case ae.Status == 0 || ae.Status >= 500 || ae.Status == 429:
				continue // keep waiting through a hiccup
			case ae.Code == "denied" || ae.Status == 403:
				return errors.New("the sign-in was refused in the browser. Nothing was saved")
			default:
				return errors.New("the code expired or was already used. Run volent login for a new one")
			}
		}
		return err
	}
	return errors.New("no sign-in within the time allowed. Run volent login when you are ready")
}

func saveSignIn(base, token, email, org, role, expires string) error {
	clean := func(s string) string { return strings.NewReplacer("\t", " ", "\n", " ", "\r", " ").Replace(s) }
	os.Remove(cfgFile("volary")) // a pick from another account means nothing here
	if err := writeCfg("token", strings.TrimSpace(token)); err != nil {
		return err
	}
	if err := writeCfg("control", base); err != nil {
		return err
	}
	return writeCfg("account", strings.Join([]string{clean(email), clean(org), clean(role), clean(expires)}, "\t"))
}

func cmdLogout(args []string) error {
	a := loadAccount()
	if a == nil {
		ok("not signed in")
		return nil
	}
	if checkBase(a.Control) == nil {
		c := &client{base: a.Control, token: a.token}
		if _, err := c.do("DELETE", "/api/v1/session", nil); err != nil && err != errSignedOut {
			warn("could not reach %s to revoke the sign-in; it is forgotten here. Revoke it in Settings there if you like.", a.Control)
		}
	}
	forgetAccount()
	ok("signed out")
	return nil
}

// --- status ----------------------------------------------------------------------

type statusDoc struct {
	SignedIn  bool     `json:"signed_in"`
	Control   string   `json:"control"`
	Email     string   `json:"email,omitempty"`
	Org       string   `json:"org,omitempty"`
	Current   string   `json:"current,omitempty"`
	Approvals int      `json:"approvals_waiting"`
	Volaries  []volary `json:"volaries"`
	Error     string   `json:"error,omitempty"`
}

func cmdHostedStatus(args []string) error {
	asJSON := false
	for _, a := range args {
		switch a {
		case "--json":
			asJSON = true
		case "--local":
			return cmdStatus(nil)
		}
	}
	a := loadAccount()
	doc := statusDoc{Control: hostedBase(a), Volaries: []volary{}}
	var err error
	if a != nil {
		var c *client
		if c, err = newClient(); err == nil {
			var vs []volary
			if vs, err = c.volaries(); err == nil {
				doc.SignedIn, doc.Email, doc.Org, doc.Volaries = true, a.Email, a.Org, vs
				doc.Current = readCfg("volary")
				for _, v := range vs {
					doc.Approvals += v.Approvals
				}
			}
		}
		if err == errSignedOut {
			err = nil // simply signed out
		}
	}
	if asJSON {
		if err != nil {
			doc.Error = err.Error()
		}
		out, _ := json.Marshal(doc)
		fmt.Println(string(out))
		return nil
	}
	if err != nil {
		return err
	}
	fmt.Println()
	if !doc.SignedIn {
		fmt.Printf("  %s  %s\n\n", bold("V O L E N T"), dim("not signed in"))
		fmt.Printf("  Sign in (free) to run agents in a sealed volary we host for you:\n    %s\n", teal("volent login"))
		legacyLine()
		fmt.Println()
		return nil
	}
	fmt.Printf("  %s  %s %s\n\n", bold("V O L E N T"), dim("signed in as"), doc.Email+dim(" · "+doc.Org))
	if len(doc.Volaries) == 0 {
		fmt.Printf("  No volary yet. Make one at %s\n", teal(doc.Control))
	} else {
		printVolaries(doc.Volaries, doc.Current)
	}
	if doc.Approvals > 0 {
		fmt.Println()
		warn("%d waiting for your approval: volent approvals", doc.Approvals)
	}
	legacyLine()
	fmt.Println()
	return nil
}

func stateMark(v volary) string {
	if v.Where == "own_machine" && !v.Online {
		return dim("○ offline")
	}
	switch v.State {
	case "running":
		return teal("● running")
	case "starting", "stopping", "deploying":
		return amber("● " + v.State)
	case "failed":
		return orange("● failed")
	case "stopped":
		return dim("○ stopped")
	}
	return dim("○ " + v.State)
}

func whereWord(w string) string {
	if w == "own_machine" {
		return "your machine"
	}
	return "hosted"
}

func printVolaries(vs []volary, current string) {
	w := 4
	for _, v := range vs {
		if len(v.Name) > w {
			w = len(v.Name)
		}
	}
	fmt.Printf("    %s\n", dim(fmt.Sprintf("%-*s  %-12s  %-12s  %s", w, "NAME", "STATE", "WHERE", "WAITING")))
	for _, v := range vs {
		pick := " "
		if v.Name == current {
			pick = teal("›")
		}
		wait := dim("-")
		if v.Approvals > 0 {
			wait = amber(fmt.Sprintf("%d approval(s)", v.Approvals))
		}
		// pad the state by its visible width
		st := stateMark(v)
		vis := len([]rune(stripANSI(st)))
		fmt.Printf("  %s %-*s  %s%s  %-12s  %s\n", pick, w, v.Name, st, strings.Repeat(" ", max(0, 12-vis)), whereWord(v.Where), wait)
	}
}

func stripANSI(s string) string {
	var b strings.Builder
	in := false
	for _, r := range s {
		switch {
		case r == 0x1b:
			in = true
		case in && r == 'm':
			in = false
		case !in:
			b.WriteRune(r)
		}
	}
	return b.String()
}

// legacyLine mentions a volary run on this computer the old way, if any.
func legacyLine() {
	if nodePID() != 0 {
		fmt.Printf("\n  %s %s\n", dim("legacy:"), "a volary also runs on this computer (volent status --local)")
	}
}

// --- use, volary start|stop ----------------------------------------------------------

func cmdUse(args []string) error {
	if len(args) != 1 {
		return errors.New("usage: volent use <volary>   (volent status lists them; \"local\" is the one on this computer)")
	}
	if args[0] == localVolary { // no account needed
		if err := writeCfg("volary", localVolary); err != nil {
			return err
		}
		ok("using the volary on this computer from now on")
		return nil
	}
	c, err := newClient()
	if err != nil {
		return err
	}
	vs, err := c.volaries()
	if err != nil {
		return err
	}
	for _, v := range vs {
		if v.Name == args[0] {
			if err := writeCfg("volary", v.Name); err != nil {
				return err
			}
			ok("using %s from now on", bold(v.Name))
			return nil
		}
	}
	return fmt.Errorf("no volary named %q in %s (volent status lists them)", args[0], readAccountOrg())
}

func readAccountOrg() string {
	if a := loadAccount(); a != nil && a.Org != "" {
		return a.Org
	}
	return "your organisation"
}

// target is the client and the volary a command acts on.
// The volary on this computer needs no account: when it is asked for (--local,
// --volary local, volent use local), or when nothing is signed in and one runs
// here, the command goes to it with its own API token and never to the
// account code.
func target(args []string) (*client, string, []string, error) {
	flag, rest := takeVolary(args)
	rest, localFlag := takeLocal(rest)
	if wantsLocal(flag, localFlag) {
		c, err := newLocalClient()
		return c, localVolary, rest, err
	}
	if flag == "" && localRunning() && !signedIn() {
		c, err := newLocalClient()
		return c, localVolary, rest, err
	}
	c, err := newClient()
	if err != nil {
		return nil, "", nil, err
	}
	v, err := pickVolary(c, flag)
	return c, v, rest, err
}

func cmdVolary(args []string) error {
	c, v, rest, err := target(args)
	if err != nil {
		return err
	}
	if len(rest) != 1 || (rest[0] != "start" && rest[0] != "stop") {
		return errors.New("usage: volent volary start|stop [--volary NAME]")
	}
	b, err := c.do("POST", vpath(v, "/"+rest[0]), nil)
	if err != nil {
		return err
	}
	var vol volary
	json.Unmarshal(b, &vol)
	if rest[0] == "start" {
		wait("starting %s (volent status shows when it is running)", bold(v))
	} else {
		wait("stopping %s", bold(v))
	}
	return nil
}

// --- agents --------------------------------------------------------------------------

const agentUsage = `usage:
  volent agent apply <agent.json> [--replace]   send an agent to the volary
  volent agent ls                               the volary's agents
  volent agent run <name> [--input TEXT]        start a run now
  volent agent stop <name>                      take it off the volary, keep its definition
  volent agent start <name>                     put a stopped agent back
  volent agent rm <name>                        remove it and forget it
  (add --volary NAME to pick a volary; --local for the one on this computer, no account)`

func cmdHostedAgent(args []string) error {
	c, v, rest, err := target(args)
	if err != nil {
		return err
	}
	if len(rest) == 0 {
		return errors.New(agentUsage)
	}
	sub, rest := rest[0], rest[1:]
	switch sub {
	case "ls", "list":
		var r struct {
			Items []map[string]any `json:"items"`
			Kept  []string         `json:"kept"`
		}
		if err := c.getJSON(vpath(v, "/agents"), &r); err != nil {
			return err
		}
		if len(r.Items) == 0 && len(r.Kept) == 0 {
			fmt.Printf("  No agents on %s yet. Send one: volent agent apply agent.json\n", bold(v))
			return nil
		}
		for _, a := range r.Items {
			name, _ := a["name"].(string)
			st, _ := a["status"].(string)
			fmt.Printf("  %s  %-28s %s\n", agentMark(st), name, dim(agentState(st)))
		}
		for _, k := range r.Kept {
			fmt.Printf("  %s  %-28s %s\n", dim("○"), k, dim("stopped (volent agent start "+k+")"))
		}
		return nil
	case "apply":
		replace := false
		var file string
		for _, a := range rest {
			if a == "--replace" {
				replace = true
			} else if file == "" {
				file = a
			}
		}
		if file == "" {
			return errors.New(agentUsage)
		}
		raw, err := readCapped(file, 1<<20)
		if err != nil {
			return err
		}
		var probe map[string]any
		if json.Unmarshal(raw, &probe) != nil {
			return fmt.Errorf("%s is not an agent file (JSON with name, instructions, model, tools)", file)
		}
		p := vpath(v, "/agents")
		if c.local {
			// The volary's own API takes manifest YAML; Control would make it.
			y, name, err := localManifest(raw)
			if err != nil {
				return fmt.Errorf("the agent was not accepted:\n  %v", err)
			}
			raw, probe["name"] = y, name
		}
		if replace && c.local {
			// The local volary updates by name+manifest; a changed manifest
			// under a live name is replaced by removing the old one first.
			if name, _ := probe["name"].(string); name != "" {
				if _, err := c.do("DELETE", vpath(v, "/agents/"+seg(name)), nil); err != nil {
					var ae *apiError
					if !errors.As(err, &ae) || ae.Status != 404 {
						return err
					}
				}
			}
		} else if replace {
			p += "?replace=true"
		}
		if _, err := c.do("POST", p, raw); err != nil {
			var ae *apiError
			if errors.As(err, &ae) && ae.Status == 422 {
				return invalidErr(ae)
			}
			return err
		}
		ok("%v is on %s", bold(fmt.Sprint(probe["name"])), v)
		return nil
	case "rm", "delete", "stop", "start", "run":
		if len(rest) < 1 {
			return errors.New(agentUsage)
		}
		name := rest[0]
		switch sub {
		case "rm", "delete":
			if _, err := c.do("DELETE", vpath(v, "/agents/"+seg(name)), nil); err != nil {
				return err
			}
			ok("%s removed from %s", bold(name), v)
		case "stop":
			if _, err := c.do("POST", vpath(v, "/agents/"+seg(name)+"/stop"), nil); err != nil {
				return err
			}
			ok("%s stopped (its definition is kept: volent agent start %s)", bold(name), name)
		case "start":
			if _, err := c.do("POST", vpath(v, "/agents/"+seg(name)+"/start"), nil); err != nil {
				return err
			}
			ok("%s is back on %s", bold(name), v)
		case "run":
			body := map[string]string{}
			for i := 1; i < len(rest); i++ {
				if rest[i] == "--input" && i+1 < len(rest) {
					body["input"] = rest[i+1]
					i++
				}
			}
			if c.local && len(body) > 0 {
				return errLocalOnlyHosted("run --input")
			}
			b, err := c.do("POST", vpath(v, "/agents/"+seg(name)+"/run"), body)
			if err != nil {
				return err
			}
			ok("run started for %s", bold(name))
			var r map[string]any
			if json.Unmarshal(b, &r) == nil {
				if id, found := r["run"]; found {
					step("run %v -- follow it: volent run logs %s", id, name)
				}
			}
		}
		return nil
	}
	return errors.New(agentUsage)
}

func invalidErr(ae *apiError) error {
	type fieldErr struct {
		Field   string `json:"field"`
		Message string `json:"message"`
	}
	var p struct {
		Errors  []fieldErr `json:"errors"`
		Details struct {
			Errors []fieldErr `json:"errors"` // the local volary's problem document
		} `json:"details"`
	}
	json.Unmarshal(ae.Body, &p)
	if len(p.Errors) == 0 {
		p.Errors = p.Details.Errors
	}
	lines := []string{"the agent was not accepted:"}
	for _, e := range p.Errors {
		lines = append(lines, "  "+e.Field+": "+e.Message)
	}
	if len(p.Errors) == 0 && ae.Msg != "" {
		lines = append(lines, "  "+ae.Msg)
	}
	return errors.New(strings.Join(lines, "\n"))
}

var agentStates = map[string]string{
	"idle": "idle", "planning": "planning", "acting": "working", "waiting_tool": "waiting on a tool",
	"waiting_approval": "waiting for your approval", "done": "finished", "failed": "failed",
}

func agentState(s string) string {
	if w, found := agentStates[s]; found {
		return w
	}
	return strings.ReplaceAll(s, "_", " ")
}

func agentMark(s string) string {
	switch s {
	case "planning", "acting", "waiting_tool":
		return teal("●")
	case "waiting_approval":
		return amber("●")
	case "failed":
		return orange("●")
	}
	return dim("○")
}

// --- run logs --------------------------------------------------------------------------

func cmdRun(args []string) error {
	c, v, rest, err := target(args)
	if err != nil {
		return err
	}
	if len(rest) < 2 || rest[0] != "logs" {
		return errors.New("usage: volent run logs <agent> [-n N] [--volary NAME]")
	}
	name, n := rest[1], 50
	for i := 2; i+1 < len(rest); i++ {
		if rest[i] == "-n" {
			n, _ = strconv.Atoi(rest[i+1])
		}
	}
	if n < 1 || n > 500 {
		n = 50
	}
	var r struct {
		Items []struct {
			Step   any            `json:"step"`
			Status string         `json:"status"`
			At     any            `json:"at"`
			Meta   map[string]any `json:"meta"`
		} `json:"items"`
	}
	if err := c.getJSON(vpath(v, "/agents/"+seg(name)+"/journal?limit="+strconv.Itoa(n)), &r); err != nil {
		return err
	}
	if len(r.Items) == 0 {
		fmt.Printf("  No steps yet for %s.\n", bold(name))
		return nil
	}
	// newest first from the volary; show oldest first, like a log
	for i := len(r.Items) - 1; i >= 0; i-- {
		it := r.Items[i]
		detail := []string{}
		if ev, _ := it.Meta["event"].(string); ev == "trigger" {
			detail = append(detail, "a run was started")
		} else if ev != "" {
			detail = append(detail, strings.ReplaceAll(ev, "_", " "))
		}
		if t, _ := it.Meta["tool"].(string); t != "" {
			detail = append(detail, "tool "+t)
		}
		if rs, _ := it.Meta["reason"].(string); rs != "" {
			detail = append(detail, strings.ReplaceAll(rs, "_", " "))
		}
		fmt.Printf("  %s %-5v %-26s %s\n", agentMark(it.Status), it.Step, agentState(it.Status), dim(strings.Join(detail, " · ")+" "+fmt.Sprint(atString(it.At))))
	}
	return nil
}

func atString(v any) string {
	switch t := v.(type) {
	case string:
		return t
	case float64:
		// milliseconds or seconds since 1970
		if t > 1e12 {
			return time.UnixMilli(int64(t)).Local().Format("15:04:05")
		}
		return time.Unix(int64(t), 0).Local().Format("15:04:05")
	}
	return ""
}

// --- approvals --------------------------------------------------------------------------

type approval struct {
	ID          string `json:"id"`
	Agent       string `json:"agent"`
	Step        any    `json:"step"`
	SHA         string `json:"artifact_sha256"`
	Artifact    string `json:"artifact"`
	Verified    bool   `json:"verified"`
	Truncated   bool   `json:"truncated"`
	What        string `json:"what"`
	RequestedAt any    `json:"requested_at"`
	RequiredFor string `json:"required_for"`
}

func listApprovals(c *client, v string) ([]approval, error) {
	var r struct {
		Items []approval `json:"items"`
	}
	err := c.getJSON(vpath(v, "/approvals"), &r)
	return r.Items, err
}

func cmdApprovals(args []string) error {
	c, v, _, err := target(args)
	if err != nil {
		return err
	}
	items, err := listApprovals(c, v)
	if err != nil {
		return err
	}
	if len(items) == 0 {
		ok("nothing waiting for your approval on %s", v)
		return nil
	}
	fmt.Println()
	for _, a := range items {
		what := a.What
		if what == "" {
			what = "use a tool"
		}
		fmt.Printf("  %s %s wants to %s\n", amber("…"), bold(a.Agent), what)
		check := teal("✓ the text below is exactly what you approve")
		if a.Truncated {
			check = amber("! long: shortened here; the fingerprint covers all of it")
		} else if !a.Verified {
			check = orange("✗ the text does not match its fingerprint; do not approve")
		}
		fmt.Printf("    %s\n", check)
		art := a.Artifact
		if len(art) > 600 {
			art = art[:600] + " …"
		}
		fmt.Printf("    %s\n", dim(art))
		fmt.Printf("    %s %s\n", dim("fingerprint"), shortSHA(a.SHA))
		fmt.Printf("    %s volent approve %s   |   volent deny %s\n\n", dim("decide:"), a.Agent, a.Agent)
	}
	return nil
}

func shortSHA(s string) string {
	if len(s) > 16 {
		return s[:12] + "…" + s[len(s)-4:]
	}
	return s
}

// decide finds the gate the person means (agent name or "agent:step" id),
// and sends the decision bound to the fingerprint that was listed.
func decide(c *client, v, who, decision string) (approval, error) {
	agent := who
	if i := strings.Index(who, ":"); i > 0 {
		agent = who[:i]
	}
	items, err := listApprovals(c, v)
	if err != nil {
		return approval{}, err
	}
	for _, a := range items {
		if a.Agent == agent && (agent == who || a.ID == who) {
			if decision == "approved" && !a.Truncated && !a.Verified {
				return a, errors.New("refusing to approve: what it shows does not match its fingerprint")
			}
			_, err := c.do("POST", vpath(v, "/approvals/"+seg(a.Agent)),
				map[string]string{"decision": decision, "artifact_sha256": a.SHA})
			return a, err
		}
	}
	return approval{}, fmt.Errorf("%s is not waiting for an approval on %s (volent approvals)", who, v)
}

func cmdDecide(decision string, args []string) error {
	c, v, rest, err := target(args)
	if err != nil {
		return err
	}
	verb := map[string]string{"approved": "approve", "rejected": "deny"}[decision]
	if len(rest) != 1 {
		return fmt.Errorf("usage: volent %s <agent> [--volary NAME]", verb)
	}
	a, err := decide(c, v, rest[0], decision)
	if err != nil {
		var ae *apiError
		if errors.As(err, &ae) && (ae.Code == "changed" || ae.Code == "not_waiting") && ae.Msg == "" {
			return errors.New("it changed or was decided since it was listed; nothing was sent. Look again: volent approvals")
		}
		return err
	}
	if decision == "approved" {
		ok("approved %s (fingerprint %s)", bold(a.Agent), shortSHA(a.SHA))
	} else {
		ok("denied %s", bold(a.Agent))
	}
	return nil
}

// --- model ------------------------------------------------------------------------------

func cmdModel(args []string) error {
	c, v, rest, err := target(args)
	if err != nil {
		return err
	}
	if len(rest) == 0 || rest[0] == "show" {
		var r struct {
			Current map[string]any `json:"current"`
			Choices []struct {
				ID    string `json:"id"`
				Label string `json:"label"`
			} `json:"choices"`
		}
		if err := c.getJSON(vpath(v, "/model"), &r); err != nil {
			return err
		}
		rows := [][2]string{}
		for _, k := range []string{"provider", "model", "base_url", "key_fingerprint"} {
			if s, _ := r.Current[k].(string); s != "" {
				rows = append(rows, [2]string{strings.ReplaceAll(k, "_", " "), s})
			}
		}
		if len(rows) == 0 {
			fmt.Printf("  %s has no model yet. Set one: volent model set anthropic claude-sonnet-5-5\n", bold(v))
		} else {
			table(rows)
		}
		return nil
	}
	if rest[0] != "set" || len(rest) < 3 {
		return errors.New("usage: volent model show | volent model set <provider> <model> [--base-url URL] [--volary NAME]\n  The API key is asked for without showing it (or read from standard input).")
	}
	body := map[string]string{"provider": rest[1], "model": rest[2]}
	for i := 3; i+1 < len(rest); i++ {
		if rest[i] == "--base-url" {
			body["base_url"] = rest[i+1]
		}
	}
	key, err := askSecret(fmt.Sprintf("API key for %s (not shown; Enter to keep the saved one): ", rest[1]))
	if err != nil {
		return err
	}
	if key != "" {
		body["api_key"] = key
	}
	b, err := c.do("PUT", vpath(v, "/model"), body)
	if err != nil {
		var ae *apiError
		if errors.As(err, &ae) && ae.Status == 422 {
			return invalidErr(ae)
		}
		return err
	}
	var r struct {
		Fingerprint string `json:"key_fingerprint"`
	}
	json.Unmarshal(b, &r)
	ok("%s now uses %s %s", bold(v), rest[1], rest[2])
	if r.Fingerprint != "" {
		step("key fingerprint %s (the key itself is never shown again)", r.Fingerprint)
	}
	return nil
}

// readSecretLine reads one line, without its line ending.
func readSecretLine(r io.Reader) (string, error) {
	var b []byte
	one := make([]byte, 1)
	for len(b) < 8192 {
		n, err := r.Read(one)
		if n == 1 {
			if one[0] == '\n' {
				break
			}
			b = append(b, one[0])
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return "", err
		}
	}
	return strings.TrimSpace(strings.TrimRight(string(b), "\r")), nil
}
