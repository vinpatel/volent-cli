package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"sort"
	"strconv"
	"strings"
)

// The volary's own API takes a manifest in its restricted YAML (block maps and
// lists, quoted strings), not the agent file the hosted service takes. On the
// hosted path Control turns an agent file into that YAML; on the local path
// volent does it here, the same way (Control.Agents.Builder). A file that is
// already a manifest (apiVersion, kind, metadata, spec) is sent as YAML as is.

type kv struct {
	k string
	v any
}
type ordered []kv

// localManifest turns an agent file (or a JSON manifest) into manifest YAML.
func localManifest(raw []byte) ([]byte, string, error) {
	var in map[string]any
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if err := d.Decode(&in); err != nil {
		return nil, "", err
	}
	if _, isManifest := in["spec"]; isManifest {
		name := ""
		if m, _ := in["metadata"].(map[string]any); m != nil {
			name, _ = m["name"].(string)
		}
		var b bytes.Buffer
		emitMap(&b, in, 0)
		return b.Bytes(), name, nil
	}
	str := func(k, def string) string {
		if s, ok := in[k].(string); ok && strings.TrimSpace(s) != "" {
			return s
		}
		return def
	}
	boolean := func(k string, def bool) bool {
		if v, ok := in[k].(bool); ok {
			return v
		}
		return def
	}
	num := func(k string) any {
		if n, ok := in[k].(json.Number); ok {
			if i, err := n.Int64(); err == nil {
				return i
			}
		}
		return nil
	}
	name := str("name", "")
	if name == "" {
		return nil, "", fmt.Errorf("name: is required")
	}
	if r := str("reach", "none"); r != "none" {
		return nil, "", fmt.Errorf("reach: presets are made by the hosted service; on the volary on this computer list the agent's tools instead (tools: name, url, method)")
	}
	var tools []any
	var approvals []any
	if ts, ok := in["tools"].([]any); ok {
		for i, t := range ts {
			m, _ := t.(map[string]any)
			tn, _ := m["name"].(string)
			url, _ := m["url"].(string)
			if tn == "" || url == "" {
				return nil, "", fmt.Errorf("tools[%d]: needs a name and a url", i)
			}
			method, _ := m["method"].(string)
			if method == "" {
				method = "GET"
			}
			tool := ordered{{"name", tn}, {"kind", "http"}, {"request", ordered{{"method", method}, {"url", url}}},
				{"capability", strings.ReplaceAll(tn, "_", "-")}}
			if desc, _ := m["description"].(string); strings.TrimSpace(desc) != "" {
				tool = append(tool, kv{"description", desc})
			}
			tools = append(tools, tool)
			if na, _ := m["needs_approval"].(bool); na {
				approvals = append(approvals, "tool:"+tn)
			}
		}
	}
	var triggers []any
	if boolean("webhook", true) {
		triggers = append(triggers, ordered{{"kind", "webhook"}})
	}
	if boolean("schedule", false) {
		triggers = append(triggers, ordered{{"kind", "schedule"}, {"cron", str("cron", "")}})
	}
	model := ordered{{"provider", str("provider", "anthropic")}, {"name", str("model", "claude-sonnet-5-5")}}
	budget := ordered{}
	for _, k := range []string{"max_concurrent", "max_tokens_per_day"} {
		if n := num(k); n != nil {
			budget = append(budget, kv{k, n})
		}
	}
	if len(budget) > 0 {
		model = append(model, kv{"budget", budget})
	}
	spec := ordered{{"class", str("class", "worker")}, {"model", model}}
	if s := str("instructions", ""); s != "" {
		spec = append(spec, kv{"instructions", s})
	}
	if len(tools) > 0 {
		spec = append(spec, kv{"tools", tools})
	}
	if len(triggers) > 0 {
		spec = append(spec, kv{"triggers", triggers})
	}
	ret := num("retention_days")
	if ret == nil {
		ret = int64(30)
	}
	spec = append(spec, kv{"state", ordered{{"retention_days", ret}}})
	if boolean("use_loop", false) {
		loop := ordered{}
		if n := num("max_iterations"); n != nil {
			loop = append(loop, kv{"max_iterations", n})
		} else {
			loop = append(loop, kv{"max_iterations", int64(8)})
		}
		if n, ok := num("model_timeout_s").(int64); ok {
			loop = append(loop, kv{"model_timeout_ms", n * 1000})
		}
		spec = append(spec, kv{"loop", loop})
	}
	if len(approvals) > 0 {
		a := ordered{{"required_for", approvals}}
		if n := num("approval_timeout_hours"); n != nil {
			a = append(a, kv{"timeout_hours", n})
		}
		spec = append(spec, kv{"approval", a})
	}
	doc := ordered{{"apiVersion", "volent/v1"}, {"kind", "Agent"}, {"metadata", ordered{{"name", name}}}, {"spec", spec}}
	var b bytes.Buffer
	emitMap(&b, doc, 0)
	return b.Bytes(), name, nil
}

func entriesOf(m any) []kv {
	switch t := m.(type) {
	case ordered:
		return t
	case map[string]any:
		keys := make([]string, 0, len(t))
		for k := range t {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		out := make([]kv, len(keys))
		for i, k := range keys {
			out[i] = kv{k, t[k]}
		}
		return out
	}
	return nil
}

func isMap(v any) bool {
	switch v.(type) {
	case ordered, map[string]any:
		return true
	}
	return false
}

func pad(n int) string { return strings.Repeat(" ", n) }

func emitMap(b *bytes.Buffer, m any, indent int) {
	for _, e := range entriesOf(m) {
		emitPair(b, e.k, e.v, indent)
	}
}

func emitPair(b *bytes.Buffer, k string, v any, indent int) {
	switch t := v.(type) {
	case ordered, map[string]any:
		b.WriteString(pad(indent) + k + ":\n")
		emitMap(b, t, indent+2)
	case []any:
		b.WriteString(pad(indent) + k + ":\n")
		for _, it := range t {
			emitItem(b, it, indent+2)
		}
	case string:
		if k == "instructions" {
			b.WriteString(pad(indent) + k + ": " + instructionsYAML(t, indent) + "\n")
		} else {
			b.WriteString(pad(indent) + k + ": " + scalarYAML(t) + "\n")
		}
	default:
		b.WriteString(pad(indent) + k + ": " + scalarYAML(v) + "\n")
	}
}

func emitItem(b *bytes.Buffer, it any, indent int) {
	if !isMap(it) {
		b.WriteString(pad(indent) + "- " + scalarYAML(it) + "\n")
		return
	}
	es := entriesOf(it)
	if len(es) == 0 {
		b.WriteString(pad(indent) + "- {}\n")
		return
	}
	var first bytes.Buffer
	emitPair(&first, es[0].k, es[0].v, indent+2)
	b.WriteString(pad(indent) + "- " + strings.TrimPrefix(first.String(), pad(indent+2)))
	for _, e := range es[1:] {
		emitPair(b, e.k, e.v, indent+2)
	}
}

func scalarYAML(v any) string {
	switch t := v.(type) {
	case nil:
		return "''"
	case bool:
		return strconv.FormatBool(t)
	case int64:
		return strconv.FormatInt(t, 10)
	case json.Number:
		return t.String()
	case string:
		return "'" + strings.ReplaceAll(t, "'", "''") + "'"
	}
	return "'" + strings.ReplaceAll(fmt.Sprint(v), "'", "''") + "'"
}

// instructionsYAML: one double-quoted line, or a | block when the text has a
// backslash (the volary's reader does not decode backslashes safely).
func instructionsYAML(text string, indent int) string {
	text = strings.ReplaceAll(text, "\r\n", "\n")
	if strings.Contains(text, `\`) {
		lines := strings.Split(strings.TrimRight(text, "\n"), "\n")
		for i, l := range lines {
			if l != "" {
				lines[i] = pad(indent+2) + strings.ReplaceAll(l, "\t", "    ")
			}
		}
		return "|\n" + strings.Join(lines, "\n")
	}
	r := strings.NewReplacer(`"`, `\"`, "\n", `\n`, "\t", `\t`)
	return `"` + r.Replace(text) + `"`
}
