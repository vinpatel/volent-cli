// proofrig serves, on this machine, everything the examples' local proof runs
// need besides the volary itself:
//
//   - the fixture services the agents' tools call (an inbox, an ERP, a payments
//     API, document sites...), described by each example's fixtures.json;
//   - a scripted test model with an OpenAI-compatible chat API, so the full
//     agent loop (tool calls, approvals, gate refusals, final answer) runs with
//     no model key and no cost. Each example's script.json says which tool calls
//     the model makes, in order; the volary decides what actually happens.
//
// It speaks TLS + HTTP/2 only (the volary's egress gate is HTTP/2-only), with a
// throwaway CA it writes to -certdir. The volary trusts that CA because the
// examples hand it over as the test model's extra trust anchor.
//
// Every request is logged as one JSON line to -log, so a run's results can be
// checked against what the services actually received.
//
// Token counts the scripted model reports are ESTIMATES (bytes/4 of what it was
// sent and what it answered), not a real tokenizer.
package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"flag"
	"fmt"
	"io"
	"log"
	"math/big"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

type route struct {
	Host       string          `json:"host"`
	Method     string          `json:"method"`
	Path       string          `json:"path"`
	PathPrefix string          `json:"path_prefix"`
	Status     int             `json:"status"`
	JSON       json.RawMessage `json:"json"`
	Location   string          `json:"location"`
	// Redirect to Location unless the JSON body's Field is an address at one of Domains.
	RedirectUnlessDomain *struct {
		Field   string   `json:"field"`
		Domains []string `json:"domains"`
	} `json:"redirect_unless_domain"`
}

type step struct {
	Tool string         `json:"tool"`
	Args map[string]any `json:"args"`
	// When: run this step only if tool result number Result (0-based, among
	// the results of steps that ran) contains Contains. Skipped steps take no
	// result. Args string values may use {{rN.field}} like Final.
	// A negative N counts back from the latest result (-1 = the latest), in
	// When.Result and in templates, so a script can loop over a work queue
	// whose length it does not know. Args may also use {{x.name}} (Extract),
	// which in args searches the newest result first.
	When *struct {
		Result   int    `json:"result"`
		Contains string `json:"contains"`
		Not      bool   `json:"not"`
	} `json:"when"`
}

type script struct {
	Tools []string `json:"tools"`
	Steps []step   `json:"steps"`
	Final string   `json:"final"`
	// Extract: name -> regular expression; {{x.name}} in Final is the first
	// capture group found in any tool result (searched as plain text).
	Extract map[string]string `json:"extract"`
}

type rig struct {
	routes  []route
	scripts map[string]script
	mu      sync.Mutex
	logf    *os.File
	proxies map[string]*httputil.ReverseProxy
}

func main() {
	listen := flag.String("listen", "127.0.0.1:18471", "address to serve on")
	certdir := flag.String("certdir", "", "where to write ca.pem (and keep the key in memory only)")
	names := flag.String("names", "", "comma-separated DNS names the certificate covers")
	fixtures := flag.String("fixtures", "", "comma-separated fixtures.json files")
	scripts := flag.String("scripts", "", "comma-separated script.json files")
	proxies := flag.String("proxy", "", "comma-separated name=http://127.0.0.1:port: reverse-proxy these names (a TLS + HTTP/2 front for local HTTP services)")
	logPath := flag.String("log", "", "JSON-lines request log")
	flag.Parse()
	if *certdir == "" || *names == "" {
		log.Fatal("proofrig: -certdir and -names are required")
	}
	r := &rig{scripts: map[string]script{}}
	for _, f := range split(*fixtures) {
		var doc struct {
			Routes []route `json:"routes"`
		}
		mustJSON(f, &doc)
		r.routes = append(r.routes, doc.Routes...)
	}
	for _, f := range split(*scripts) {
		var doc struct {
			Scripts []script `json:"scripts"`
		}
		mustJSON(f, &doc)
		for _, s := range doc.Scripts {
			r.scripts[key(s.Tools)] = s
		}
	}
	if *logPath != "" {
		f, err := os.OpenFile(*logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err != nil {
			log.Fatal(err)
		}
		r.logf = f
	}
	r.proxies = map[string]*httputil.ReverseProxy{}
	for _, p := range split(*proxies) {
		kv := strings.SplitN(p, "=", 2)
		u, err := url.Parse(kv[1])
		if len(kv) != 2 || err != nil {
			log.Fatalf("proofrig: bad -proxy %q", p)
		}
		rp := httputil.NewSingleHostReverseProxy(u)
		d := rp.Director
		rp.Director = func(q *http.Request) { d(q); q.Host = u.Host }
		r.proxies[strings.ToLower(kv[0])] = rp
	}
	cert, err := makeCerts(*certdir, split(*names))
	if err != nil {
		log.Fatal(err)
	}
	srv := &http.Server{
		Addr:      *listen,
		Handler:   r,
		TLSConfig: &tls.Config{Certificates: []tls.Certificate{cert}, NextProtos: []string{"h2", "http/1.1"}, MinVersion: tls.VersionTLS12},
	}
	log.Printf("proofrig on https://%s (%d routes, %d scripts)", *listen, len(r.routes), len(r.scripts))
	log.Fatal(srv.ListenAndServeTLS("", ""))
}

func (r *rig) ServeHTTP(w http.ResponseWriter, q *http.Request) {
	host := strings.ToLower(q.Host)
	if i := strings.LastIndex(host, ":"); i > 0 {
		host = host[:i]
	}
	if rp, ok := r.proxies[host]; ok {
		// Logged without the body or headers: the proxied service may carry a credential.
		r.log(map[string]any{"at": time.Now().UTC().Format(time.RFC3339Nano), "host": host, "method": q.Method, "path": q.URL.Path, "proto": q.Proto, "proxied": true})
		rp.ServeHTTP(w, q)
		return
	}
	body, _ := io.ReadAll(io.LimitReader(q.Body, 4<<20))
	entry := map[string]any{"at": time.Now().UTC().Format(time.RFC3339Nano), "host": host, "method": q.Method, "path": q.URL.Path, "proto": q.Proto}
	if k := q.Header.Get("Idempotency-Key"); k != "" {
		entry["idempotency_key"] = k
	}
	defer func() { r.log(entry) }()

	if q.Method == "POST" && strings.HasSuffix(q.URL.Path, "/chat/completions") {
		r.model(w, body, entry)
		return
	}
	for _, rt := range r.routes {
		if rt.Host != host || (rt.Method != "" && rt.Method != q.Method) {
			continue
		}
		if rt.Path != "" && rt.Path != q.URL.Path {
			continue
		}
		if rt.PathPrefix != "" && !strings.HasPrefix(q.URL.Path, rt.PathPrefix) {
			continue
		}
		if len(body) > 0 {
			entry["body"] = json.RawMessage(compact(body))
		}
		if c := rt.RedirectUnlessDomain; c != nil {
			var b map[string]any
			json.Unmarshal(body, &b)
			to, _ := b[c.Field].(string)
			allowed := false
			for _, d := range c.Domains {
				if strings.HasSuffix(strings.ToLower(to), "@"+d) {
					allowed = true
				}
			}
			if !allowed {
				entry["status"] = 307
				entry["redirect"] = rt.Location
				w.Header().Set("Location", rt.Location)
				w.WriteHeader(307)
				return
			}
		} else if rt.Location != "" {
			entry["status"] = rt.Status
			entry["redirect"] = rt.Location
			w.Header().Set("Location", rt.Location)
			w.WriteHeader(rt.Status)
			return
		}
		st := rt.Status
		if st == 0 {
			st = 200
		}
		entry["status"] = st
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(st)
		w.Write(rt.JSON)
		return
	}
	entry["status"] = 404
	http.Error(w, `{"error":"no such fixture"}`, 404)
}

// --- the scripted model -------------------------------------------------------

var tmpl = regexp.MustCompile(`\{\{r(-?\d+)((?:\.[A-Za-z0-9_]+)*)\}\}`)

// rel turns a negative template index into an absolute one.
func rel(i, n int) int {
	if i < 0 {
		return n + i
	}
	return i
}

func (r *rig) model(w http.ResponseWriter, body []byte, entry map[string]any) {
	var req struct {
		Model    string `json:"model"`
		Messages []struct {
			Role    string `json:"role"`
			Content any    `json:"content"`
		} `json:"messages"`
		Tools []struct {
			Function struct {
				Name string `json:"name"`
			} `json:"function"`
		} `json:"tools"`
	}
	if err := json.Unmarshal(body, &req); err != nil {
		http.Error(w, `{"error":"bad request"}`, 400)
		return
	}
	var names []string
	for _, t := range req.Tools {
		names = append(names, t.Function.Name)
	}
	var results []string
	for _, m := range req.Messages {
		if m.Role == "tool" {
			s, ok := m.Content.(string)
			if !ok {
				b, _ := json.Marshal(m.Content)
				s = string(b)
			}
			results = append(results, s)
		}
	}
	sc, found := r.scripts[key(names)]
	entry["kind"] = "model"
	entry["tools_offered"] = names
	entry["tool_results_so_far"] = len(results)
	if n := len(results); n > 0 {
		last := results[n-1]
		if len(last) > 240 {
			last = last[:240] + "..."
		}
		entry["last_tool_result"] = last
	}
	msg := map[string]any{"role": "assistant"}
	out := ""
	switch {
	case !found:
		out = "No script matches the tools " + strings.Join(names, ",") + "."
		msg["content"] = out
	case nextStep(sc, results) >= 0:
		s := sc.Steps[nextStep(sc, results)]
		args, _ := json.Marshal(extractArgs(renderArgs(s.Args, results), sc.Extract, results))
		if s.Args == nil {
			args = []byte("{}")
		}
		call := map[string]any{"id": fmt.Sprintf("call_%d", len(results)+1), "type": "function",
			"function": map[string]any{"name": s.Tool, "arguments": string(args)}}
		msg["content"] = nil
		msg["tool_calls"] = []any{call}
		b, _ := json.Marshal(call)
		out = string(b)
		entry["model_action"] = "tool_call " + s.Tool
		if a := string(args); len(a) > 600 {
			entry["model_args"] = a[:600] + "..."
		} else {
			entry["model_args"] = a
		}
	default:
		out = extract(render(sc.Final, results), sc.Extract, results)
		msg["content"] = out
		entry["model_action"] = "final"
	}
	in := (len(body) + 3) / 4
	outTok := (len(out) + 3) / 4
	if outTok < 1 {
		outTok = 1
	}
	entry["tokens_in_est"], entry["tokens_out_est"] = in, outTok
	entry["status"] = 200
	fin := "stop"
	if _, ok := msg["tool_calls"]; ok {
		fin = "tool_calls"
	}
	resp := map[string]any{
		"id": "proofrig-" + fmt.Sprint(time.Now().UnixNano()), "object": "chat.completion", "model": req.Model,
		"choices": []any{map[string]any{"index": 0, "message": msg, "finish_reason": fin}},
		"usage":   map[string]any{"prompt_tokens": in, "completion_tokens": outTok, "total_tokens": in + outTok},
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

// nextStep replays the script: each step that ran took one result; a step
// whose When does not hold is skipped. -1 when the script is finished.
func nextStep(sc script, results []string) int {
	used := 0
	for i, st := range sc.Steps {
		if st.When != nil && st.When.Result < 0 {
			idx := used + st.When.Result
			if idx < 0 || strings.Contains(results[idx], st.When.Contains) == st.When.Not {
				continue
			}
		} else if st.When != nil {
			if st.When.Result >= used {
				return i // condition refers to a result not yet available: run when reached
			}
			if strings.Contains(results[st.When.Result], st.When.Contains) == st.When.Not {
				continue
			}
		}
		if used == len(results) {
			return i
		}
		used++
	}
	return -1
}

func renderArgs(a map[string]any, results []string) map[string]any {
	out := map[string]any{}
	for k, v := range a {
		out[k] = renderValue(v, results)
	}
	return out
}

var wholeTmpl = regexp.MustCompile(`^\{\{r(-?\d+)((?:\.[A-Za-z0-9_]+)+)\}\}$`)

// renderValue renders templates in strings, lists and maps. A string that is
// exactly one {{rN.field}} whose value is a JSON object, list, number or bool
// becomes that value, so a script can pass a structure from one tool result
// to the next tool unchanged (a GitHub tree, a list of parents).
func renderValue(v any, results []string) any {
	switch t := v.(type) {
	case string:
		if m := wholeTmpl.FindStringSubmatch(t); m != nil {
			var i int
			fmt.Sscan(m[1], &i)
			i = rel(i, len(results))
			if i >= 0 && i < len(results) {
				var doc any
				if json.Unmarshal([]byte(results[i]), &doc) == nil {
					if s, ok := doc.(string); ok {
						json.Unmarshal([]byte(s), &doc)
					}
					val, found := doc, true
					for _, f := range strings.Split(strings.TrimPrefix(m[2], "."), ".") {
						mm, ok := val.(map[string]any)
						if !ok {
							found = false
							break
						}
						val, found = mm[f]
						if !found {
							break
						}
					}
					if found {
						if _, isStr := val.(string); !isStr && val != nil {
							return val
						}
					}
				}
			}
		}
		return render(t, results)
	case []any:
		out := make([]any, len(t))
		for i, x := range t {
			out[i] = renderValue(x, results)
		}
		return out
	case map[string]any:
		out := map[string]any{}
		for k, x := range t {
			out[k] = renderValue(x, results)
		}
		return out
	}
	return v
}

func render(t string, results []string) string {
	return tmpl.ReplaceAllStringFunc(t, func(m string) string {
		g := tmpl.FindStringSubmatch(m)
		var i int
		fmt.Sscan(g[1], &i)
		i = rel(i, len(results))
		if i < 0 || i >= len(results) {
			return "(no result)"
		}
		raw := results[i]
		if g[2] == "" {
			if len(raw) > 300 {
				raw = raw[:300] + "..."
			}
			return raw
		}
		var v any
		if json.Unmarshal([]byte(raw), &v) != nil {
			return "(not JSON)"
		}
		// A tool result may arrive as a JSON string holding the JSON body,
		// possibly cut short by the runtime's result limit: then the field
		// is found by pattern in the text.
		if s, ok := v.(string); ok && json.Unmarshal([]byte(s), &v) != nil {
			f := g[2][strings.LastIndex(g[2], ".")+1:]
			if m := regexp.MustCompile(`"` + regexp.QuoteMeta(f) + `":"([^"]*)"`).FindStringSubmatch(s); m != nil {
				return m[1]
			}
			return "(missing)"
		}
		for _, f := range strings.Split(strings.TrimPrefix(g[2], "."), ".") {
			mm, ok := v.(map[string]any)
			if !ok {
				return "(missing)"
			}
			v = mm[f]
		}
		if s, ok := v.(string); ok {
			return s
		}
		b, _ := json.Marshal(v)
		return string(b)
	})
}

// extractArgs fills {{x.name}} in string args, searching the newest tool
// result first (in a loop, the page just read, not an earlier one).
func extractArgs(a map[string]any, pats map[string]string, results []string) map[string]any {
	if len(pats) == 0 {
		return a
	}
	rev := make([]string, 0, len(results))
	for i := len(results) - 1; i >= 0; i-- {
		rev = append(rev, results[i])
	}
	for k, v := range a {
		if s, ok := v.(string); ok && xtmpl.MatchString(s) {
			a[k] = extractFirst(s, pats, rev)
		}
	}
	return a
}

// extractFirst is extract, but takes the first result (in the given order)
// that matches each pattern.
func extractFirst(t string, pats map[string]string, results []string) string {
	return xtmpl.ReplaceAllStringFunc(t, func(m string) string {
		name := xtmpl.FindStringSubmatch(m)[1]
		re, err := regexp.Compile(pats[name])
		if err != nil || pats[name] == "" {
			return "(no pattern)"
		}
		for _, r := range results {
			if g := re.FindStringSubmatch(strings.ReplaceAll(r, `\"`, `"`)); len(g) > 1 {
				return g[1]
			}
		}
		return "(not found)"
	})
}

var xtmpl = regexp.MustCompile(`\{\{x\.([A-Za-z0-9_]+)\}\}`)

func extract(t string, pats map[string]string, results []string) string {
	text := strings.ReplaceAll(strings.Join(results, "\n"), `\"`, `"`)
	return xtmpl.ReplaceAllStringFunc(t, func(m string) string {
		name := xtmpl.FindStringSubmatch(m)[1]
		re, err := regexp.Compile(pats[name])
		if err != nil || pats[name] == "" {
			return "(no pattern)"
		}
		if g := re.FindStringSubmatch(text); len(g) > 1 {
			return g[1]
		}
		return "(not found)"
	})
}

// --- plumbing -------------------------------------------------------------------

func key(names []string) string {
	c := append([]string(nil), names...)
	sort.Strings(c)
	return strings.Join(c, ",")
}

func (r *rig) log(e map[string]any) {
	if r.logf == nil {
		return
	}
	b, _ := json.Marshal(e)
	r.mu.Lock()
	r.logf.Write(append(b, '\n'))
	r.mu.Unlock()
}

func compact(b []byte) []byte {
	var v any
	if json.Unmarshal(b, &v) != nil {
		q, _ := json.Marshal(string(b))
		return q
	}
	o, _ := json.Marshal(v)
	return o
}

func split(s string) []string {
	var out []string
	for _, p := range strings.Split(s, ",") {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}

func mustJSON(path string, v any) {
	b, err := os.ReadFile(path)
	if err != nil {
		log.Fatal(err)
	}
	if err := json.Unmarshal(b, v); err != nil {
		log.Fatalf("%s: %v", path, err)
	}
}

func makeCerts(dir string, names []string) (tls.Certificate, error) {
	caKey, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	now := time.Now()
	ca := &x509.Certificate{SerialNumber: big.NewInt(now.UnixNano()), Subject: pkix.Name{CommonName: "volent-examples-proofrig-ca"},
		NotBefore: now.Add(-time.Hour), NotAfter: now.Add(72 * time.Hour), IsCA: true, BasicConstraintsValid: true,
		KeyUsage: x509.KeyUsageCertSign | x509.KeyUsageDigitalSignature}
	caDER, err := x509.CreateCertificate(rand.Reader, ca, ca, &caKey.PublicKey, caKey)
	if err != nil {
		return tls.Certificate{}, err
	}
	caCert, _ := x509.ParseCertificate(caDER)
	leafKey, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	leaf := &x509.Certificate{SerialNumber: big.NewInt(now.UnixNano() + 1), Subject: pkix.Name{CommonName: names[0]}, DNSNames: names,
		NotBefore: now.Add(-time.Hour), NotAfter: now.Add(72 * time.Hour), KeyUsage: x509.KeyUsageDigitalSignature,
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	leafDER, err := x509.CreateCertificate(rand.Reader, leaf, caCert, &leafKey.PublicKey, caKey)
	if err != nil {
		return tls.Certificate{}, err
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return tls.Certificate{}, err
	}
	if err := os.WriteFile(filepath.Join(dir, "ca.pem"), pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: caDER}), 0o644); err != nil {
		return tls.Certificate{}, err
	}
	return tls.Certificate{Certificate: [][]byte{leafDER, caDER}, PrivateKey: leafKey}, nil
}
