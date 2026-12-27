#!/usr/bin/env python3
"""AEOrank on VOLENT, the driver behind e2e.sh. Standard library only.

Provisions the volary (secrets, model, prices, budgets, digest, two agents on
compressed schedules), then waits for both schedules to fire and checks what
happened:

  1. the scan agent's scheduled run scores every site through AEOrank's scan
     endpoint, and the scores match `aeorank-cli scan` run on the same sites
     right after (score, grade, all 36 dimensions, the same pages);
  2. the fix agent's scheduled run takes AEOrank's draft and opens a pull
     request on the fake GitHub; creating the branch and opening the pull
     request are each held until approved, and nothing reaches the fake
     GitHub's refs or pulls endpoint before its approval;
  3. a second scan gives the digest something to compare; a $0 budget refuses
     a run; the digest is sent and AEOrank adds score changes to it;
  4. token counts become an estimated cost per scan (Anthropic list price).

Writes RUN_DIR/results.json and exits 0 only if every check passes. The token
for the volary's API and the agents' tokens are read from files, never argv.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
AGENTS = ["aeorank-scan", "aeorank-fix"]
# Anthropic list prices, USD per million tokens (Claude Haiku 5.5, Sonnet 5.5), as used by the
# Control price table (2026-12-26).
HAIKU = (0.10, 0.50)
SONNET = (2.0, 10.0)

ap = argparse.ArgumentParser()
for a in ["volary", "token-file", "run-dir", "rig-port", "rig-addr", "ca", "api-host", "github-host",
          "aeorank-url", "agent-token-file", "digest-token-file", "github-token-file", "sites-json",
          "fake-github-log", "repos", "cli"]:
    ap.add_argument("--" + a, required=True)
ap.add_argument("--model", default="mock")
ap.add_argument("--schedule-wait", type=int, default=900)
A = ap.parse_args()
TOKEN = open(A.token_file).read().strip()
SITES = json.load(open(A.sites_json))
SITE_URLS = [s["url"] for s in SITES]
RES = {"checks": {}, "approvals": [], "notes": []}
T0 = time.time()


def say(*a):
    print(*a, flush=True)


def check(name, ok, detail=""):
    RES["checks"][name] = {"pass": bool(ok), "detail": detail}
    say("  %s  %s%s" % ("PASS" if ok else "FAIL", name, (": " + detail) if detail else ""))
    return ok


def api(method, path, body=None, ctype="application/json", idem=True, base=None, token=None):
    url = (base or A.volary) + path
    data = None
    headers = {"Authorization": "Bearer " + (token or TOKEN)}
    if body is not None:
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        headers["Content-Type"] = ctype
    if method not in ("GET", "HEAD") and idem:
        headers["Idempotency-Key"] = "aeorank-e2e-%d-%s" % (time.time_ns(), os.urandom(3).hex())
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw.decode(errors="replace")[:500]}


def must(st_body, what, ok=(200, 201)):
    st, body = st_body
    if st not in ok:
        say("FAILED: %s (HTTP %s): %s" % (what, st, json.dumps(body)[:600]))
        sys.exit(2)
    return body


def aeorank(path):
    tok = open(A.agent_token_file).read().strip()
    return api("GET", path, base=A.aeorank_url, token=tok)[1]


def host(h):
    return "%s:%s" % (h, A.rig_port)


# ------------------------------------------------------------------ provision
say("\n== Provision: secrets, model, prices, budgets, digest, agents")
for name, f, h in [("aeorank_volent_token", A.agent_token_file, A.api_host),
                   ("aeorank_digest_token", A.digest_token_file, A.api_host),
                   ("github_token", A.github_token_file, A.github_host)]:
    must(api("PUT", "/v1/secrets/" + name, {"value": open(f).read().strip(), "hosts": [h]}, idem=False), "secret " + name)
    say("  secret %s bound to %s" % (name, h))

PRICES = {"prices": [{"provider": "openai_compatible", "model": "claude-haiku-5-5",
                      "input_usd_per_mtok": HAIKU[0], "output_usd_per_mtok": HAIKU[1]},
                     {"provider": "anthropic", "model": "claude-haiku-5-5",
                      "input_usd_per_mtok": HAIKU[0], "output_usd_per_mtok": HAIKU[1]}]}
if A.model == "mock":
    names = ["llm.proof.test", A.api_host, A.github_host]
    doc = {"provider": "openai_compatible", "host": host("llm.proof.test"), "base_path": "/v1",
           "api_key": "proofrig-not-a-secret", "model": "claude-haiku-5-5", "ca_pem": open(A.ca).read(),
           "host_entries": {n: A.rig_addr for n in names}}
    must(api("PUT", "/v1/system/models/aeorank-haiku", doc), "model aeorank-haiku")
    say("  model aeorank-haiku: scripted test model standing in for claude-haiku-5-5 (no key, no cost)")
else:
    say("  model aeorank-haiku: using the configuration already on the volary (key set by the founder)")
must(api("PUT", "/v1/system/prices", PRICES), "prices")
BUDGETS = {"volary": {"usd": 5, "period": "day"},
           "agents": {"aeorank-scan": {"usd": 1, "period": "day"}, "aeorank-fix": {"usd": 1, "period": "day"}}}
must(api("PUT", "/v1/system/budgets", BUDGETS), "budgets")
now = datetime.now(timezone.utc)
digest_time = (now + timedelta(hours=1)).strftime("%H:%M")
must(api("PUT", "/v1/system/digest", {
    "enabled": True, "time": digest_time, "url": "https://%s/api/volent/v1/digest" % host(A.api_host),
    "auth": {"secret": "aeorank_digest_token", "header": "Authorization", "scheme": "Bearer"}}), "digest")
say("  prices (Haiku 5.5 list), budgets ($5/day volary, $1/day each agent), digest daily %s UTC" % digest_time)

# Compressed schedules: the scan fires at the next 5-minute slot at least ~1 minute away, the fix 2 minutes later.
m = now.minute + (2 if now.second < 40 else 3)
scan_min, fix_min = m % 5, (m + 2) % 5
CRON = {"aeorank-scan": "%d/5 * * * *" % scan_min, "aeorank-fix": "%d/5 * * * *" % fix_min}


def render(name):
    t = open(os.path.join(HERE, "agents", name + ".agent.yaml")).read()
    return (t.replace("{{API_HOST}}", host(A.api_host)).replace("{{GITHUB_HOST}}", host(A.github_host))
             .replace("{{CRON}}", CRON[name]).replace("{{SITES}}", json.dumps(SITE_URLS))
             .replace("{{SITE_LIST}}", " ".join(SITE_URLS)))


for name in AGENTS:
    api("DELETE", "/v1/agents/" + name)
    must(api("POST", "/v1/agents", render(name), ctype="application/yaml"), "agent " + name)
    st, d = api("GET", "/v1/agents/" + name)
    say("  agent %s: cron %s, next fire %s" % (name, CRON[name], (d.get("schedule") or [{}])[0].get("next_fire_at")))

# ------------------------------------------------------------------ approvals
FAKE_LOG = A.fake_github_log


def decide(name, d):
    ap = d.get("approval") or {}
    if not ap.get("id"):
        return
    try:
        art = json.loads(ap.get("artifact") or "{}")
    except ValueError:
        art = {}
    tool = art.get("name") or ap.get("required_for")
    # The stand-in person reads the held call before deciding: it must be the fix's own repo
    # and branch, as AEOrank drafted it.
    args = art.get("arguments") or {}
    repos = {s["repo"] for s in SITES}
    ok_repo = "%s/%s" % (args.get("owner"), args.get("repo")) in repos
    decision = "approved" if ok_repo else "rejected"
    st, _ = api("POST", "/v1/approvals/" + urllib.request.quote(ap["id"], safe=""),
                {"decision": decision, "artifact_sha256": ap["artifact_sha256"]})
    rec = {"agent": name, "id": ap["id"], "required_for": ap.get("required_for"), "tool": tool,
           "decision": decision, "decided_at": time.time(), "http": st,
           "artifact_sha256": ap["artifact_sha256"], "what": json.dumps(args)[:300]}
    RES["approvals"].append(rec)
    say("  %s waited for a person on %s -> %s (sha256 %s...)" % (name, ap.get("required_for"), decision, ap["artifact_sha256"][:12]))


def agent(name):
    return api("GET", "/v1/agents/" + name)[1]


def run_id(d):
    return (d.get("loop") or {}).get("run")


def finished(d, before):
    lp = d.get("loop") or {}
    return lp.get("run") and lp.get("run") != before and lp.get("outcome") is not None and d.get("status") != "waiting_approval"


def fake_log():
    if not os.path.exists(FAKE_LOG):
        return []
    # Only the API paths: the harness's own readiness probe on "/" is not a GitHub call.
    return [e for e in (json.loads(l) for l in open(FAKE_LOG) if l.strip()) if e["path"].startswith("/repos/")]


def scans_since(t):
    return [s for s in aeorank("/api/volent/v1/scans?limit=1000").get("scans", [])
            if datetime.fromisoformat(s["at"].replace("Z", "+00:00")).timestamp() >= t]


def cli_scan(url):
    out = subprocess.run(A.cli.split() + ["scan", url, "--format", "json", "--no-files", "--no-report", "--no-star-ask"],
                         capture_output=True, text=True, timeout=600, env=dict(os.environ, CI="1"))
    d = json.loads(out.stdout)
    pages = sorted(p["url"] for p in d.get("pages", []))
    import hashlib
    return {"score": d["score"], "grade": d["grade"], "pagesScanned": d.get("pagesScanned"),
            "dimensions": {x["id"]: x["score"] for x in d["dimensions"]},
            "pagesSha256": hashlib.sha256("\n".join(pages).encode()).hexdigest(), "version": d.get("version")}


# ------------------------------------------------------------------ schedules
say("\n== Schedules: waiting for both agents' first scheduled slot (compressed 5-minute cron)")
fires, runs, done = {}, {}, set()
compare = None
deadline = time.time() + A.schedule_wait
while time.time() < deadline and len(done) < 2:
    for name in AGENTS:
        if name in done:
            continue
        d = agent(name)
        lf = (d.get("schedule") or [{}])[0].get("last_fire")
        if lf and name not in fires:
            fires[name] = lf
            runs[name] = {"t_fire": time.time()}
            say("  %s fired: slot %s, %s" % (name, lf.get("slot"), lf.get("outcome")))
        if d.get("status") == "waiting_approval":
            decide(name, d)
            continue
        if name in fires and finished(d, None):
            runs[name].update(doc=d, t_done=time.time())
            done.add(name)
            say("  %s run %s finished: %s, %s model calls, %s tokens" % (
                name, run_id(d), d["loop"].get("outcome"), d["loop"].get("iterations"), d["loop"].get("tokens")))
            if name == "aeorank-scan":
                # Compare with the CLI now, while the sites are as the scan saw them.
                say("\n== Same pages, same scores: aeorank-cli scan on each site, right after the volary's run")
                vol = {s["site"]: s for s in scans_since(runs[name]["t_fire"] - 5)}
                compare = []
                for u in SITE_URLS:
                    c = cli_scan(u)
                    v = vol.get(u)
                    vd = {x["id"]: x["score"] for x in v["dimensions"]} if v else None
                    same = bool(v) and v["score"] == c["score"] and v["grade"] == c["grade"] and \
                        vd == c["dimensions"] and len(vd) == 36 and v["pagesSha256"] == c["pagesSha256"]
                    compare.append({"site": u, "volary_scan": v and {k: v[k] for k in ("id", "score", "grade", "pagesScanned", "pagesSha256", "resultSha256")},
                                    "cli": {k: c[k] for k in ("score", "grade", "pagesScanned", "pagesSha256", "version")},
                                    "dimensions_equal": vd == c["dimensions"], "dimensions": len(c["dimensions"]), "match": same})
                    say("    %s  volary %s (%s, %s pages)  cli %s %s (%s, %s pages)  %s" % (
                        u, v and v["score"], v and v["grade"], v and v["pagesScanned"], c["version"], c["score"], c["grade"],
                        c["pagesScanned"], "MATCH" if same else "DIFFER"))
                say("\n== Schedules (continued)")
    time.sleep(2)

RES["schedules"] = {n: {"cron": CRON[n], "last_fire": fires.get(n)} for n in AGENTS}
check("schedules fired (both agents, on the volary's own clock)",
      all((fires.get(n) or {}).get("outcome") == "started" for n in AGENTS), json.dumps({n: (fires.get(n) or {}).get("slot") for n in AGENTS}))
scan_doc = (runs.get("aeorank-scan") or {}).get("doc") or {}
fix_doc = (runs.get("aeorank-fix") or {}).get("doc") or {}
RES["scan_run"] = scan_doc.get("loop")
RES["fix_run"] = fix_doc.get("loop")
check("scheduled scan run done", (scan_doc.get("loop") or {}).get("outcome") == "done", (scan_doc.get("loop") or {}).get("output") or "")
RES["cli_comparison"] = compare
check("scan scores match aeorank-cli (score, grade, 36 dimensions, same pages)",
      bool(compare) and all(c["match"] for c in compare),
      "; ".join("%s %s" % (c["site"], "match" if c["match"] else "DIFFER") for c in (compare or [])))
out = (scan_doc.get("loop") or {}).get("output") or ""
check("the agent's answer carries the same scores",
      bool(compare) and all(("%s %s/100" % (c["site"], c["cli"]["score"])) in out for c in compare), out.replace("\n", " | ")[:300])

# ------------------------------------------------------------------ fix + approvals + PR
say("\n== Fix agent: approval, then the pull request on the fake GitHub")
log = fake_log()
RES["fake_github_requests"] = log
appr = {a["required_for"]: a for a in RES["approvals"] if a["agent"] == "aeorank-fix"}
refs = [e for e in log if e["method"] == "POST" and e["path"].endswith("/git/refs")]
pulls = [e for e in log if e["method"] == "POST" and e["path"].endswith("/pulls")]
check("fix run done", (fix_doc.get("loop") or {}).get("outcome") == "done", (fix_doc.get("loop") or {}).get("output") or "")
check("approval required and given before the branch was created",
      "tool:github_create_branch" in appr and appr["tool:github_create_branch"]["decision"] == "approved"
      and len(refs) == 1 and refs[0]["at"] >= appr["tool:github_create_branch"]["decided_at"] - 0.5 and refs[0]["status"] == 201,
      "approved %s, ref created %s" % (appr.get("tool:github_create_branch", {}).get("decided_at"), refs and refs[0]["at"]))
check("approval required and given before the pull request was opened",
      "tool:github_open_pr" in appr and appr["tool:github_open_pr"]["decision"] == "approved"
      and len(pulls) == 1 and pulls[0]["at"] >= appr["tool:github_open_pr"]["decided_at"] - 0.5 and pulls[0]["status"] == 201,
      "approved %s, PR opened %s" % (appr.get("tool:github_open_pr", {}).get("decided_at"), pulls and pulls[0]["at"]))
ok_calls = [e for e in log if e.get("status") in (200, 201)]
check("PR call made to the fake GitHub endpoint, through the gate, with the vault token",
      len(pulls) == 1 and all(e.get("auth_ok") for e in log) and len(ok_calls) == 5,
      "%d calls: %s; User-Agent seen: %s" % (len(log), ", ".join("%s %s %s" % (e["method"], e["path"].split("/", 4)[-1], e["status"]) for e in log),
                                             sorted({e["user_agent"] for e in log})))
# The commit is real: read it back from the throwaway repo.
pr_detail = None
if pulls and pulls[0].get("pull"):
    head = pulls[0]["pull"]["head"]
    repo = pulls[0]["path"].split("/")[2:4]
    gitdir = os.path.join(A.repos, repo[0], repo[1] + ".git")
    files = subprocess.run(["git", "--git-dir", gitdir, "show", "--stat", "--format=%H %s", "refs/heads/" + head],
                           capture_output=True, text=True).stdout.strip()
    fx = aeorank("/api/volent/v1/digests?limit=1").get("fixes", [])
    pr_detail = {"repo": "/".join(repo), "head": head, "git_show": files, "aeorank_fix_records": fx}
    say("  commit in %s on %s:\n%s" % ("/".join(repo), head, "\n".join("    " + l for l in files.splitlines())))
    check("AEOrank recorded the pull request", any(f["status"] == "pr_opened" and f["prUrl"] for f in fx),
          "; ".join("%s %s %s" % (f["kind"], f["status"], f["prUrl"]) for f in fx))
RES["pull_request"] = pr_detail

# ------------------------------------------------------------------ second scan (for score changes)
say("\n== A second scan, so the digest has a change to report")
before = run_id(agent("aeorank-scan"))
st, body = api("POST", "/v1/agents/aeorank-scan/trigger", {"input": "Scan these sites: " + " ".join(SITE_URLS)})
check("manual trigger accepted", st in (200, 201, 202), "HTTP %s" % st)
t1 = time.time()
while time.time() - t1 < 600:
    d = agent("aeorank-scan")
    if finished(d, before):
        break
    time.sleep(2)
RES["scan_run_2"] = d.get("loop")
say("  second scan: %s | %s" % (d["loop"].get("outcome"), (d["loop"].get("output") or "").replace("\n", " | ")))

# ------------------------------------------------------------------ $0 budget
say("\n== Budget: aeorank-scan at $0 must refuse the next run")
b0 = json.loads(json.dumps(BUDGETS))
b0["agents"]["aeorank-scan"]["usd"] = 0
must(api("PUT", "/v1/system/budgets", b0), "budgets $0")
st, body = api("POST", "/v1/agents/aeorank-scan/trigger", {"input": "budget check"})
RES["budget_refusal"] = {"http": st, "body": body}
check("budget refusal at $0", st == 409 and body.get("code") == "budget_exhausted",
      "HTTP %s %s: %s" % (st, body.get("code"), (body.get("detail") or "")[:160]))
must(api("PUT", "/v1/system/budgets", BUDGETS), "budgets restored")

# ------------------------------------------------------------------ digest
say("\n== Digest: send one now; AEOrank adds score changes")
st, body = api("POST", "/v1/system/digest/send", {})
RES["digest_send"] = body
dg = aeorank("/api/volent/v1/digests?limit=5").get("digests", [])
last = dg[-1] if dg else {}
RES["digest_received"] = last
check("digest delivered to AEOrank's endpoint", st == 200 and body.get("state") == "delivered" and bool(dg),
      "volary: %s; AEOrank: %s" % (body.get("state"), last.get("volarySummary", "")[:200]))
ch = last.get("scoreChanges") or []
check("digest carries score changes for every site",
      len(ch) == len(SITE_URLS) and all(c["score"] is not None and c["previous"] is not None and c["delta"] is not None for c in ch),
      "; ".join("%s %s (%+d)" % (c["site"], c["score"], c["delta"] or 0) for c in ch if c["score"] is not None))

# ------------------------------------------------------------------ ledger + cost
say("\n== Spend: the volary's ledger, and the estimated model cost per scan")
st, ledger = api("GET", "/v1/system/ledger?period=month")
RES["ledger"] = ledger
rig = [json.loads(l) for l in open(os.path.join(A.run_dir, "rig.log")) if l.strip()]
model_calls = [e for e in rig if e.get("kind") == "model"]


def tokens(pred):
    sel = [e for e in model_calls if pred(set(e.get("tools_offered") or []))]
    return sum(e["tokens_in_est"] for e in sel), sum(e["tokens_out_est"] for e in sel), len(sel), sum(1 for e in sel if e.get("model_action") == "final")


si, so, sn, sruns = tokens(lambda t: t == {"scan_site"})
fi, fo, fn, fruns = tokens(lambda t: "next_fix" in t)
n_scans = max(sruns, 1) * len(SITE_URLS)
usd = lambda i, o, p: i * p[0] / 1e6 + o * p[1] / 1e6
RES["cost_estimate"] = {
    "label": "ESTIMATE: token counts are the scripted model's bytes/4 of the real prompts and tool results; priced at Anthropic list prices per MTok (Haiku 5.5 $0.10 in / $0.50 out; Sonnet 5.5 $2 / $10 for comparison)" if A.model == "mock" else "measured tokens from the provider, list prices",
    "scan_runs": sruns, "sites_per_run": len(SITE_URLS), "scan_model_calls": sn, "scan_tokens_in": si, "scan_tokens_out": so,
    "per_scan_tokens_in": round(si / n_scans), "per_scan_tokens_out": round(so / n_scans),
    "per_scan_usd_haiku": round(usd(si, so, HAIKU) / n_scans, 7), "per_scan_usd_sonnet": round(usd(si, so, SONNET) / n_scans, 7),
    "per_run_usd_haiku": round(usd(si, so, HAIKU) / max(sruns, 1), 7),
    "fix_runs": fruns, "fix_model_calls": fn, "fix_tokens_in": fi, "fix_tokens_out": fo,
    "per_fix_pr_usd_haiku": round(usd(fi, fo, HAIKU) / max(fruns, 1), 7),
    "per_month_daily_scan_3_sites_usd_haiku": round(usd(si, so, HAIKU) / max(sruns, 1) * 30, 5),
}
ce = RES["cost_estimate"]
say("  scan: %d runs x %d sites, %d model calls, %d in / %d out tokens" % (sruns, len(SITE_URLS), sn, si, so))
say("  per scan (one site): %d in / %d out tokens = $%.6f on Haiku 5.5 (estimate), $%.6f on Sonnet 5.5" % (
    ce["per_scan_tokens_in"], ce["per_scan_tokens_out"], ce["per_scan_usd_haiku"], ce["per_scan_usd_sonnet"]))
say("  per fix pull request: %d in / %d out tokens = $%.6f on Haiku 5.5 (estimate)" % (fi, fo, ce["per_fix_pr_usd_haiku"]))
agents_spend = {a.get("agent"): a.get("spent_usd") for a in (ledger.get("agents") or [])}
check("ledger metered both agents", all(n in agents_spend for n in AGENTS), json.dumps(agents_spend))

# ------------------------------------------------------------------ egress: what left the volary
st, eg = api("GET", "/v1/system/egress/log?limit=1000")
hosts = {}
for e in eg.get("entries", []):
    if not e.get("system"):
        k = "%s %s %s" % (e["verdict"], e.get("agent"), e["host"])
        hosts[k] = hosts.get(k, 0) + 1
RES["egress"] = hosts
allowed = {k.split()[2] for k in hosts if k.startswith("allow")}
check("only the allowed hosts were reached", allowed <= {"llm.proof.test", A.api_host, A.github_host}, json.dumps(hosts))

RES["seconds"] = round(time.time() - T0)
RES["pass"] = all(c["pass"] for c in RES["checks"].values())
json.dump(RES, open(os.path.join(A.run_dir, "results.json"), "w"), indent=1, default=str)
say("\n%s: %d/%d checks" % ("PASS" if RES["pass"] else "FAIL", sum(c["pass"] for c in RES["checks"].values()), len(RES["checks"])))
sys.exit(0 if RES["pass"] else 1)
