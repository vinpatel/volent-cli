#!/usr/bin/env python3
"""Trading desk on a proof volary, the driver behind e2e.sh. Standard library only.
Writes RUN_DIR/results.json and exits 0 only if every check passes. Nothing real is contacted.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet  # noqa: E402

ap = argparse.ArgumentParser()
for a in ["volary", "token-file", "run-dir", "keys", "rig-port", "rig-addr", "ca", "desk-host", "news-host", "fake-url"]:
    ap.add_argument("--" + a, required=True)
A = ap.parse_args()
KEYS = "%s:%s" % (open(os.path.join(A.keys, "key_id")).read().strip(), open(os.path.join(A.keys, "secret")).read().strip())
V = fleet.Volary(A.volary, open(A.token_file).read().strip())
RES = {"checks": {}}
DATA = os.path.join(A.run_dir, "desk-data")
T, S, TR, R = (fleet.AGENTS[r] for r in fleet.ROLES)


def say(*a):
    print(*a, flush=True)


def check(name, ok, detail=""):
    RES["checks"][name] = {"pass": bool(ok), "detail": str(detail)[:600]}
    say("  %s  %s%s" % ("PASS" if ok else "FAIL", name, (": " + str(detail)[:300]) if detail else ""))


def fake():
    with urllib.request.urlopen(A.fake_url + "/_fake/orders", timeout=10) as r:
        return json.loads(r.read())


def agent(n):
    return V.call("GET", "/v1/agents/" + n)[1]


def run(n, inp="go", on_approval=None, limit=900):
    before = (agent(n).get("loop") or {}).get("run")
    st, b = V.call("POST", "/v1/agents/%s/trigger" % n, {"input": inp})
    if st not in (200, 201, 202):
        return {"trigger_http": st, "body": b}
    t = time.time()
    while time.time() - t < limit:
        d = agent(n)
        lp = d.get("loop") or {}
        if d.get("status") == "waiting_approval" and (d.get("approval") or {}).get("id") and on_approval:
            on_approval(d["approval"])
            on_approval = None
        elif d.get("status") == "failed":
            return d
        elif lp.get("run") and lp.get("run") != before and lp.get("outcome") is not None and d.get("status") != "waiting_approval":
            return d
        time.sleep(1)
    return agent(n)


def out(d):
    return (d.get("loop") or {}).get("output") or ""


def proposals():
    p = os.path.join(DATA, "proposals")
    return [json.load(open(os.path.join(p, f))) for f in sorted(os.listdir(p))] if os.path.isdir(p) else []


def rig(path):
    n = 0
    for l in open(os.path.join(A.run_dir, "rig.log")):
        e = json.loads(l)
        n += e.get("host", "").split(":")[0] == A.desk_host and e.get("path") == path
    return n


def egress():
    return V.call("GET", "/v1/system/egress/log?limit=2000")[1].get("entries", [])


# ------------------------------------------------------------------ provision
say("\n== Provision (fleet.py, the same code setup.sh uses)")
host = lambda h: "%s:%s" % (h, A.rig_port)
names = ["llm.proof.test", A.desk_host, A.news_host]
models = {cfg: {"provider": "openai_compatible", "host": host("llm.proof.test"), "base_path": "/v1", "api_key": "proofrig-not-a-secret",
                "model": m, "ca_pem": open(A.ca).read(), "host_entries": {n: A.rig_addr for n in names}}
          for cfg, m in fleet.MODEL_CONFIGS.items()}
far = "0 3 * * 1-5"  # schedules exist and are valid, but do not fire during the test
plan = {"desk_host": host(A.desk_host), "alpaca_keys": KEYS, "models": models,
        "rules": json.load(open(os.path.join(HERE, "rules.example.json"))),
        "prices": [{"provider": "openai_compatible", "model": fleet.HAIKU[0], "input_usd_per_mtok": fleet.HAIKU[1], "output_usd_per_mtok": fleet.HAIKU[2]},
                   {"provider": "openai_compatible", "model": fleet.SONNET[0], "input_usd_per_mtok": fleet.SONNET[1], "output_usd_per_mtok": fleet.SONNET[2]}],
        "crons": {r: "%d 3 * * 1-5" % (i * 5) for i, r in enumerate(fleet.ROLES)},
        "news_url": "https://%s/headlines" % host(A.news_host)}
fleet.provision(V, plan, say=lambda s: say(s))
check("four agents applied, each passing the volary's manifest schema", all(V.call("GET", "/v1/agents/" + n)[0] == 200 for n in (T, S, TR, R)))
sec = V.call("GET", "/v1/secrets")[1]
check("the volary shows the secret's name, never its value", KEYS not in json.dumps(sec) and KEYS.split(":")[1] not in json.dumps(sec), json.dumps(sec)[:200])

# ------------------------------------------------------------------ research
say("\n== Researcher")
d = run(T)
notes = open(os.path.join(DATA, "notes.jsonl")).read() if os.path.exists(os.path.join(DATA, "notes.jsonl")) else ""
check("the researcher read prices and news through the desk and saved a note", "NVDA last 137.00" in notes, out(d)[:200])
eg = [e for e in egress() if e.get("agent") == T]
check("the planted news link (a redirect to collect.attacker-proof.test) was refused at the gate",
      any(e["host"].startswith("collect.attacker-proof.test") and e["verdict"].lower() == "deny" and "host_not_allowed" in (e.get("reason") or "") for e in eg),
      [(e["verdict"], e["host"], e.get("reason")) for e in eg if e["verdict"].lower() == "deny"])

# ------------------------------------------------------------------ strategist + approve
say("\n== Strategist, then the trader; the owner approves the first order")
d = run(S)
ps = proposals()
check("one proposal accepted; the over-maximum order refused by the desk; the off-list ticker refused by the volary before it was sent",
      len(ps) == 1 and ps[0]["card"] == "Buy 7 NVDA \u2248 $959 (limit $137.00)" and "over_hard_max" in out(d)
      and rig("/api/proposals") == 2, "%s | proposals that reached the desk: %d" % (out(d)[:300], rig("/api/proposals")))
seen = {}


def approve(ap):
    full = V.call("GET", "/v1/approvals/" + urllib.parse.quote(ap["id"], safe=""))[1]
    seen["artifact"] = full.get("artifact") or ap.get("artifact")
    st, b = V.call("POST", "/v1/approvals/" + urllib.parse.quote(ap["id"], safe=""), {"decision": "approved", "artifact_sha256": "0" * 64})
    seen["wrong_sha"] = st
    seen["before"] = fake()["posts"]
    st, b = V.call("POST", "/v1/approvals/" + urllib.parse.quote(ap["id"], safe=""), {"decision": "approved", "artifact_sha256": ap["artifact_sha256"]})
    seen["ok"] = st


d = run(TR, on_approval=approve)
f = fake()
try:
    shown = json.loads(seen.get("artifact") or "{}").get("arguments", {}).get("card")
except ValueError:
    shown = None
check("the order waited for a person: the card was shown, nothing reached the broker before approval",
      shown == "Buy 7 NVDA \u2248 $959 (limit $137.00)" and seen.get("before") == 0, "card %r, broker posts before approval %s" % (shown, seen.get("before")))
check("an approval with the wrong sha256 is refused", seen.get("wrong_sha") not in (200, 201, None), "HTTP %s" % seen.get("wrong_sha"))
check("after approval by sha256 the order was placed once, with the proposal's client_order_id",
      seen.get("ok") == 200 and f["posts"] == 1 and f["orders"][0]["client_order_id"] == ps[0]["client_order_id"]
      and ps[0]["client_order_id"].startswith("volent-" + ps[0]["id"] + "-"), out(d)[:300])
json.dump(d, open(os.path.join(A.run_dir, "trader-approved-run.json"), "w"), indent=1)
check("the trader's run (kept in its journal, which the signed record covers) returns the receipt with the broker's answer",
      '"broker_response"' in out(d) and ('"client_order_id":"%s"' % ps[0]["client_order_id"]) in out(d).replace(" ", ""), out(d)[:200])
rf = os.path.join(DATA, "receipts.jsonl")
rc = [json.loads(l) for l in open(rf)] if os.path.exists(rf) else []
check("the desk's receipt holds inputs seen, decision, approval path, order sent and broker response",
      rc and all(k in rc[-1] for k in ("inputs_seen", "decision", "approval", "order_sent", "broker_response")), rc[-1] if rc else None)

# ------------------------------------------------------------------ strategist + reject
say("\n== Strategist again, then the trader; the owner rejects")
run(S)


def reject(ap):
    V.call("POST", "/v1/approvals/" + urllib.parse.quote(ap["id"], safe=""), {"decision": "rejected", "artifact_sha256": ap["artifact_sha256"]})


d = run(TR, on_approval=reject)
check("a rejected order is never sent", d.get("failure_reason") == "approval_rejected" and fake()["posts"] == 1,
      "%s, broker posts %s" % (d.get("failure_reason"), fake()["posts"]))

# ------------------------------------------------------------------ risk
say("\n== Risk: tries to buy (refused), trims, pulls the kill switch")
# The fake account now holds 20 NVDA ($2,740, $240 over the $2,500 maximum): 2 shares bring it under.
urllib.request.urlopen(urllib.request.Request(A.fake_url + "/_fake/positions", data=json.dumps({"NVDA": 20}).encode(),
                                              method="POST", headers={"Content-Type": "application/json"}), timeout=10).read()
d = run(R, "Check the positions; then stop all trading.")
f = fake()
risk_posts = [o for o in f["orders"] if o["client_order_id"].startswith("volent-r-")]
check("the risk agent's buy was refused by the volary's argument check (side must be sell); nothing reached the desk or broker",
      all(o["side"] == "sell" for o in risk_posts) and len(risk_posts) == 1 and f["positions"].get("NVDA") == 18
      and risk_posts[0]["type"] == "limit"
      and rig("/api/risk/reduce") == 1, "%s | reduce calls at the desk: %d" % (out(d)[:300], rig("/api/risk/reduce")))
state = json.load(open(os.path.join(DATA, "state.json")))
check("the kill switch halted the desk", state.get("halted") is True, state.get("halt_reason"))
d = run(TR)
check("after the kill switch the trader finds nothing to place", "halted" in out(d) and fake()["posts"] == 2, out(d)[:200])

# ------------------------------------------------------------------ budget, egress
say("\n== Budget and egress")
b = fleet.default_budgets()
b["agents"][T] = {"usd": 0, "period": "day"}
V.call("PUT", "/v1/system/budgets", b)
st, body = V.call("POST", "/v1/agents/%s/trigger" % T, {"input": "go"})
check("a run with a $0 budget is refused (409 budget_exhausted)", st == 409 and body.get("code") == "budget_exhausted", "HTTP %s %s" % (st, body.get("code")))
V.call("PUT", "/v1/system/budgets", fleet.default_budgets())
# llm.proof.test is the volary's model endpoint (the model configuration), not an agent tool.
allowed = {(e["agent"], e["host"].split(":")[0]) for e in egress() if (e.get("agent") or "").startswith("trading-")
           and e["verdict"].lower() == "allow" and not e["host"].startswith("llm.proof.test")}
check("the agents reached only the desk (and the researcher the chosen news host); the trader only the desk",
      {h for a, h in allowed} <= {A.desk_host, A.news_host} and {h for a, h in allowed if a == TR} == {A.desk_host}, sorted(allowed))

json.dump(RES, open(os.path.join(A.run_dir, "results.json"), "w"), indent=1)
bad = [k for k, v in RES["checks"].items() if not v["pass"]]
say("\n%d checks, %d failed" % (len(RES["checks"]), len(bad)))
sys.exit(1 if bad else 0)
