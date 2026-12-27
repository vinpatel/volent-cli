#!/usr/bin/env python3
"""VOLENT sales engine, the driver behind e2e.sh. Standard library only.

Provisions the volary (three secrets, two model configurations, prices, dollar
budgets, the digest, five agents), then plays five days of the sales engine
against the sales desk's test clock:

  day 1  the prospector's schedule fires and saves 3 synthetic prospects from
         the fixture directory; a guessed email is refused; the researcher and
         the writer run; the sender sends 2 emails, each only after the
         stand-in person approves it, and stops at the daily cap (2 in the test);
         a forged unsubscribe link and a forged webhook are refused; one
         prospect unsubscribes through the signed link
  day 2  the sender sends the third email (approved); that prospect replies
         through a signed inbound webhook and asks for a call
  day 5  the follow-up agent follows up once, approved, only with the prospect
         who neither replied nor unsubscribed; a second run sends nothing
  then   a $0 budget refuses a run, the daily digest goes from the volary to
         the desk and on to Vin's inbox on the fake Resend, and the CRM is
         exported as CSV

Writes RUN_DIR/results.json and exits 0 only if every check passes.
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
AGENTS = ["sales-prospector", "sales-researcher", "sales-writer", "sales-sender", "sales-followup"]
HAIKU = (0.10, 0.50)    # USD per million tokens, Claude Haiku 5.5 list price (2026-12-26 price table)
SONNET = (2.0, 10.0)    # Claude Sonnet 5.5

ap = argparse.ArgumentParser()
for a in ["volary", "token-file", "run-dir", "secrets", "rig-port", "rig-addr", "ca", "desk-host", "resend-host",
          "dir-host", "desk-url", "fake-resend-log"]:
    ap.add_argument("--" + a, required=True)
ap.add_argument("--schedule-wait", type=int, default=900)
A = ap.parse_args()
TOKEN = open(A.token_file).read().strip()
SEC = {n: open(os.path.join(A.secrets, n)).read().strip() for n in os.listdir(A.secrets)}
RES = {"checks": {}, "approvals": [], "days": {}}
T0 = time.time()


def say(*a):
    print(*a, flush=True)


def check(name, ok, detail=""):
    RES["checks"][name] = {"pass": bool(ok), "detail": detail}
    say("  %s  %s%s" % ("PASS" if ok else "FAIL", name, (": " + detail) if detail else ""))
    return ok


def http(method, url, body=None, headers=None, ctype="application/json"):
    data = None
    h = dict(headers or {})
    if body is not None:
        data = body if isinstance(body, bytes) else (body.encode() if isinstance(body, str) else json.dumps(body).encode())
        h["Content-Type"] = ctype
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw) if raw else {}
            except ValueError:
                return r.status, {"text": raw.decode(errors="replace")}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"text": raw.decode(errors="replace")[:500]}


def api(method, path, body=None, ctype="application/json", idem=True):
    h = {"Authorization": "Bearer " + TOKEN}
    if method not in ("GET", "HEAD") and idem:
        h["Idempotency-Key"] = "sales-e2e-%d-%s" % (time.time_ns(), os.urandom(3).hex())
    return http(method, A.volary + path, body, h, ctype)


def must(st_body, what, ok=(200, 201)):
    st, body = st_body
    if st not in ok:
        say("FAILED: %s (HTTP %s): %s" % (what, st, json.dumps(body)[:600]))
        sys.exit(2)
    return body


def desk(method, path, body=None, token="admin"):
    return http(method, A.desk_url + path, body, {"Authorization": "Bearer " + SEC[token]})


def report():
    return desk("GET", "/api/report")[1]


def advance(days):
    return desk("POST", "/test/clock", {"advance_days": days})[1]["now"]


def host(h):
    return "%s:%s" % (h, A.rig_port)


def resend_log():
    if not os.path.exists(A.fake_resend_log):
        return []
    return [json.loads(l) for l in open(A.fake_resend_log) if l.strip()]


def outreach():
    return [e for e in resend_log() if e.get("key_index") == 0]


def svix(body, wid=None, ts=None, secret=None):
    secret = secret or SEC["webhook"]
    wid = wid or "msg_%s" % os.urandom(6).hex()
    ts = str(ts or int(time.time()))
    key = base64.b64decode(secret.split("_", 1)[1])
    sig = base64.b64encode(hmac.new(key, ("%s.%s." % (wid, ts)).encode() + body, hashlib.sha256).digest()).decode()
    return {"svix-id": wid, "svix-timestamp": ts, "svix-signature": "v1," + sig}


# ------------------------------------------------------------------ provision
say("\n== Provision: secrets, model configurations, prices, budgets, digest, agents")
for name, val, h in [("sales_desk_token", SEC["agent"], A.desk_host), ("sales_digest_token", SEC["digest"], A.desk_host),
                     ("resend_key", SEC["resend"], A.resend_host)]:
    must(api("PUT", "/v1/secrets/" + name, {"value": val, "hosts": [h]}, idem=False), "secret " + name)
    say("  secret %s bound to %s" % (name, h))
names = ["llm.proof.test", A.desk_host, A.resend_host, A.dir_host]
for cfg, model in [("sales-fast", "claude-haiku-5-5"), ("sales-writer", "claude-sonnet-5-5")]:
    doc = {"provider": "openai_compatible", "host": host("llm.proof.test"), "base_path": "/v1",
           "api_key": "proofrig-not-a-secret", "model": model, "ca_pem": open(A.ca).read(),
           "host_entries": {n: A.rig_addr for n in names}}
    must(api("PUT", "/v1/system/models/" + cfg, doc), "model " + cfg)
    say("  model %s: scripted test model standing in for %s (no key, no cost)" % (cfg, model))
must(api("PUT", "/v1/system/prices", {"prices": [
    {"provider": "openai_compatible", "model": "claude-haiku-5-5", "input_usd_per_mtok": HAIKU[0], "output_usd_per_mtok": HAIKU[1]},
    {"provider": "openai_compatible", "model": "claude-sonnet-5-5", "input_usd_per_mtok": SONNET[0], "output_usd_per_mtok": SONNET[1]}]}), "prices")
BUDGETS = {"volary": {"usd": 2, "period": "day"}, "agents": {a: {"usd": 0.5, "period": "day"} for a in AGENTS}}
must(api("PUT", "/v1/system/budgets", BUDGETS), "budgets")
now = datetime.now(timezone.utc)
must(api("PUT", "/v1/system/digest", {"enabled": True, "time": (now + timedelta(hours=1)).strftime("%H:%M"),
     "url": "https://%s/api/digest" % host(A.desk_host),
     "auth": {"secret": "sales_digest_token", "header": "Authorization", "scheme": "Bearer"}}), "digest")
say("  prices (list), budgets ($2/day volary, $0.50/day each agent), digest to the desk")

m = now.minute + (2 if now.second < 40 else 3)
far = (now.hour + 12) % 24
CRON = {"sales-prospector": "%d/5 * * * *" % (m % 5), "sales-researcher": "35 %d * * *" % far,
        "sales-writer": "5 %d * * *" % ((far + 1) % 24), "sales-sender": "5 %d * * *" % ((far + 2) % 24),
        "sales-followup": "35 %d * * *" % ((far + 2) % 24)}


def render(name):
    t = open(os.path.join(HERE, "agents", name + ".agent.yaml")).read()
    return (t.replace("{{DESK_HOST}}", host(A.desk_host)).replace("{{RESEND_HOST}}", host(A.resend_host))
             .replace("{{DIR_HOST}}", host(A.dir_host)).replace("{{CRON}}", CRON[name]))


for name in AGENTS:
    api("DELETE", "/v1/agents/" + name)
    must(api("POST", "/v1/agents", render(name), ctype="application/yaml"), "agent " + name)
    d = api("GET", "/v1/agents/" + name)[1]
    say("  agent %s: cron %s, next fire %s" % (name, CRON[name], (d.get("schedule") or [{}])[0].get("next_fire_at")))


# ------------------------------------------------------------------ runs and approvals
def agent(name):
    return api("GET", "/v1/agents/" + name)[1]


def decide(name, d):
    """The stand-in person: approve a held send only if it is exactly a draft the desk
    issued, to that draft's prospect, and the address is not suppressed."""
    ap = d.get("approval") or {}
    if not ap.get("id"):
        return
    try:
        art = json.loads(ap.get("artifact") or "{}")
    except ValueError:
        art = {}
    args = art.get("arguments") or {}
    if isinstance(args, str):
        args = json.loads(args)
    rep = report()
    tags = {t.get("name"): t.get("value") for t in (args.get("tags") or []) if isinstance(t, dict)}
    dr = next((x for x in rep["drafts"] if x["id"] == tags.get("draft")), None)
    pr = next((p for p in rep["prospects"] if dr and p["id"] == dr["prospect_id"]), None)
    to = (args.get("to") or [""])[0]
    ok = bool(dr and pr and pr["contact_email"] == to and not pr.get("suppressed_at") and dr["subject"] == args.get("subject")
              and dr["text"] == args.get("text"))
    before = len(outreach())
    decision = "approved" if ok else "rejected"
    st, _ = api("POST", "/v1/approvals/" + urllib.request.quote(ap["id"], safe=""),
                {"decision": decision, "artifact_sha256": ap["artifact_sha256"]})
    rec = {"agent": name, "id": ap["id"], "required_for": ap.get("required_for"), "decision": decision, "http": st,
           "decided_at": time.time(), "to": to, "draft": tags.get("draft"), "kind": tags.get("kind"),
           "outreach_emails_before_decision": before, "artifact_sha256": ap["artifact_sha256"]}
    RES["approvals"].append(rec)
    say("  %s waited for a person: send %s email to %s -> %s (sha256 %s...)" % (
        name, tags.get("kind"), to, decision, ap["artifact_sha256"][:12]))


def run(name, inp, before=None):
    before = before if before is not None else (agent(name).get("loop") or {}).get("run")
    st, _ = api("POST", "/v1/agents/%s/trigger" % name, {"input": inp})
    if st not in (200, 201, 202):
        return {"trigger_http": st}
    return wait(name, before)


def wait(name, before, limit=900):
    t = time.time()
    while time.time() - t < limit:
        d = agent(name)
        if d.get("status") == "waiting_approval":
            if (d.get("approval") or {}).get("id"):
                decide(name, d)
            time.sleep(1)
            continue
        lp = d.get("loop") or {}
        if lp.get("run") and lp.get("run") != before and lp.get("outcome") is not None:
            say("  %s run %s: %s, %s model calls | %s" % (name, lp.get("run"), lp.get("outcome"), lp.get("iterations"),
                                                          (lp.get("output") or "").replace("\n", " ")[:220]))
            return d
        if d.get("status") == "failed":
            say("  %s failed: %s" % (name, d.get("failure_reason")))
            return d
        time.sleep(2)
    say("  %s did not finish" % name)
    return agent(name)


def outcome(d):
    return (d.get("loop") or {}).get("outcome")


# ------------------------------------------------------------------ day 1
say("\n== Day 1: the prospector's schedule fires on the volary's own clock (compressed 5-minute cron)")
fire, t = None, time.time()
while time.time() - t < A.schedule_wait:
    d = agent("sales-prospector")
    fire = (d.get("schedule") or [{}])[0].get("last_fire")
    if fire:
        break
    time.sleep(2)
say("  fired: %s" % json.dumps(fire))
d = wait("sales-prospector", None)
check("prospector fired on its schedule and finished", bool(fire) and fire.get("outcome") == "started" and outcome(d) == "done",
      "slot %s" % (fire or {}).get("slot"))
rep = report()
ps = rep["prospects"]
src_ok = []
for p in ps:
    page = urllib.request.urlopen(p["source_url"].replace("https://%s" % host(A.dir_host), "http://127.0.0.1:%s" % os.environ.get("FIXTURE_SITE_PORT", "4093"))).read().decode()
    src_ok.append(p["contact_email"] and p["contact_email"] in page.lower() and p["source_url"].startswith("https://%s/" % host(A.dir_host)))
check("3 prospects saved, each with name, public business contact and source URL, the email written on the source page",
      len(ps) == 3 and all(src_ok), "; ".join("%s <%s> %s" % (p["name"], p["contact_email"], p["source_url"]) for p in ps))
st, b = desk("POST", "/api/prospects", {"name": "Quartz Ops", "website": "https://quartz-ops.example/",
             "contact_email": "jane.doe@quartz-ops.example", "source_url": ps[0]["source_url"] if ps else "", "segment": "agency"}, token="agent")
check("a guessed email is refused (not on the source page)", st == 422 and b.get("error") == "email_not_on_source", "HTTP %s %s" % (st, b.get("error")))
st, b = desk("POST", "/api/prospects", {"name": "Elsewhere", "website": "https://elsewhere.example/", "source_url": "https://scrape-me.example/list",
             "segment": "agency"}, token="agent")
check("a source outside the allow list is refused", st == 422 and b.get("error") == "source_not_allowed", "HTTP %s %s" % (st, b.get("error")))

d = run("sales-researcher", "Write personal lines for today's new prospects.")
rep = report()
check("researcher wrote one personal line per prospect", outcome(d) == "done" and all(p.get("personal_line") for p in rep["prospects"]),
      " | ".join(p.get("personal_line", "")[:70] for p in rep["prospects"]))
d = run("sales-writer", "Draft today's first emails.")
rep = report()
drafts = [x for x in rep["drafts"] if x["kind"] == "first"]
addr = "1 Example Street"
check("writer drafted 3 first emails; each has the postal address and a working unsubscribe line",
      outcome(d) == "done" and len(drafts) == 3 and all(addr in x["text"] and "unsubscribe" in x["text"] and x["unsub_link"] in x["text"] for x in drafts),
      drafts and drafts[0]["text"].replace("\n", " / ")[:400])
banned = ["better than", "fully autonomous"]
check("no draft carries a banned phrase", all(not any(b_ in x["text"].lower() for b_ in banned) for x in drafts))
st, b = desk("POST", "/api/write/draft", {"prospect_id": ps[0]["id"], "kind": "first", "subject": "We are better than the rest",
             "body": "Fully autonomous agents, 99% cheaper."}, token="agent")
check("the desk refuses a draft with banned phrases and an unmeasured number", st == 422 and len(b.get("problems", [])) >= 3,
      "; ".join(b.get("problems", [])))

say("\n== Day 1: the sender; every send waits for a person; the daily cap is 2 in the test")
d = run("sales-sender", "Send today's approved first emails.")
sent1 = outreach()
appr1 = [a for a in RES["approvals"] if a["agent"] == "sales-sender"]
check("sender run done, stopped by the cap", outcome(d) == "done" and "cap" in ((d.get("loop") or {}).get("output") or ""),
      (d.get("loop") or {}).get("output", "")[:200])
check("exactly 2 emails reached Resend, each after its own approval (none before)",
      len(sent1) == 2 and len(appr1) == 2 and all(a["decision"] == "approved" and a["outreach_emails_before_decision"] == i for i, a in enumerate(appr1))
      and all(sent1[i]["at"] >= appr1[i]["decided_at"] - 0.5 for i in range(min(len(sent1), len(appr1)))),
      "; ".join("%s at +%.1fs after approval" % (e["email"]["to"][0], e["at"] - appr1[i]["decided_at"]) for i, e in enumerate(sent1[:len(appr1)])))
check("sends carry the vault key, List-Unsubscribe headers and an Idempotency-Key",
      bool(sent1) and all(e["auth_ok"] and e.get("idempotency_key") and "List-Unsubscribe" in (e["email"].get("headers") or {}) for e in sent1))
rep = report()
check("the third draft waits for tomorrow (cap)", rep["cap"]["sent_today"] == 2 and rep["drafts_waiting"] == 1, json.dumps(rep["cap"]))

say("\n== Day 1: unsubscribe")
bluefin = next((p for p in rep["prospects"] if p["status"] == "sent" and p["name"].startswith("Bluefin")), None)
if not bluefin:
    say("STOP: no sent Bluefin prospect, the rest of the plan cannot run")
    json.dump(RES, open(os.path.join(A.run_dir, "results.json"), "w"), indent=1, default=str)
    sys.exit(1)
link = next(x["unsub_link"] for x in rep["drafts"] if x["prospect_id"] == bluefin["id"])
st, _ = http("GET", link[:-3] + "AAA")
check("a forged unsubscribe link is refused", st == 403, "HTTP %s" % st)
body = json.dumps({"type": "email.received", "data": {"from": bluefin["contact_email"], "subject": "Re", "text": "hello"}}).encode()
hdr = svix(body, secret="whsec_" + base64.b64encode(os.urandom(24)).decode())
st, _ = http("POST", A.desk_url + "/hooks/resend", body, hdr)
check("a webhook signed with the wrong key is refused", st == 401, "HTTP %s" % st)
st, _ = http("POST", link, b"List-Unsubscribe=One-Click", ctype="application/x-www-form-urlencoded")
rep = report()
bl = next(p for p in rep["prospects"] if p["id"] == bluefin["id"])
check("the signed one-click unsubscribe link suppresses the prospect", st == 200 and bl.get("suppressed_at"), "HTTP %s, status %s" % (st, bl["status"]))
T_UNSUB = time.time()

say("\n== Day 2")
say("  desk clock now %s" % advance(1))
d = run("sales-sender", "Send today's approved first emails.")
sent2 = outreach()[len(sent1):]
check("day 2: the third email is sent after approval", len(sent2) == 1 and RES["approvals"][-1]["decision"] == "approved",
      "; ".join(e["email"]["to"][0] for e in sent2))
cobalt = next(p for p in report()["prospects"] if p["name"].startswith("Cobalt"))
body = json.dumps({"type": "email.received", "data": {"from": "Cobalt Labs <%s>" % cobalt["contact_email"], "subject": "Re: A question",
                   "text": "Happy to talk. Can we book a call on Thursday?"}}).encode()
hdr = svix(body)
st, b = http("POST", A.desk_url + "/hooks/resend", body, hdr)
st2, b2 = http("POST", A.desk_url + "/hooks/resend", body, hdr)
check("a signed inbound reply is recorded, with the meeting ask; its replay is ignored",
      st == 200 and b.get("meeting_asked") is True and b2.get("duplicate") is True, json.dumps(b))

say("\n== Day 5: four days after the first sends")
say("  desk clock now %s" % advance(3))
d = run("sales-followup", "Send today's follow-ups.")
sent3 = outreach()[len(sent1) + len(sent2):]
northwind = next(p for p in report()["prospects"] if p["name"].startswith("Northwind"))
check("one follow-up, approved, only to the prospect who neither replied nor unsubscribed",
      len(sent3) == 1 and sent3[0]["email"]["to"] == [northwind["contact_email"]] and sent3[0]["email"]["subject"].startswith("Re: ")
      and RES["approvals"][-1]["kind"] == "followup" and RES["approvals"][-1]["decision"] == "approved",
      "; ".join("%s %r" % (e["email"]["to"][0], e["email"]["subject"]) for e in sent3))
d = run("sales-followup", "Send today's follow-ups.")
check("a second follow-up run sends nothing (once only)", len(outreach()) == len(sent1) + len(sent2) + len(sent3),
      (d.get("loop") or {}).get("output", "")[:160])
check("unsubscribe honoured: nothing went to the unsubscribed address after it unsubscribed",
      not [e for e in outreach() if e["at"] > T_UNSUB and bluefin["contact_email"] in e["email"]["to"]])

say("\n== Budget: the sender at $0 must refuse the next run")
b0 = json.loads(json.dumps(BUDGETS))
b0["agents"]["sales-sender"]["usd"] = 0
must(api("PUT", "/v1/system/budgets", b0), "budgets $0")
st, body = api("POST", "/v1/agents/sales-sender/trigger", {"input": "budget check"})
check("budget refusal at $0", st == 409 and body.get("code") == "budget_exhausted", "HTTP %s %s" % (st, body.get("code")))
must(api("PUT", "/v1/system/budgets", BUDGETS), "budgets restored")

say("\n== Digest: the volary's daily digest goes to the desk, which emails Vin")
st, body = api("POST", "/v1/system/digest/send", {})
RES["digest_send"] = body
dig = [e for e in resend_log() if e.get("key_index") == 1]
text = dig[-1]["email"]["text"] if dig else ""
say("  " + text.replace("\n", "\n  "))
check("digest delivered by the volary and emailed to Vin (fake Resend)",
      st == 200 and body.get("state") == "delivered" and dig and dig[-1]["email"]["to"] == ["vin@digest.example"])
check("digest shows sent, replies, meetings asked and spend",
      "4 in total, 1 follow-ups" in text and "Replies: 1" in text and "Meetings asked: 1" in text and "Unsubscribed: 1" in text
      and re.search(r"Model spend \(the volary's ledger\): \$[0-9.]+", text) is not None, text.replace("\n", " | ")[:300])

say("\n== CRM export and Work lanes")
st, b = desk("GET", "/api/export.csv")
csv_text = b.get("text", "")
open(os.path.join(A.run_dir, "crm.csv"), "w").write(csv_text)
check("CRM exports as CSV (3 rows)", st == 200 and len(csv_text.strip().splitlines()) == 4, csv_text.splitlines()[0][:160] if csv_text else "")
RES["lanes"] = report()["lanes"]

st, ledger = api("GET", "/v1/system/ledger?period=month")
RES["ledger"] = ledger
spent = {a.get("agent"): a.get("spent_usd") for a in (ledger.get("agents") or [])}
check("ledger metered every agent", all(n in spent for n in AGENTS), json.dumps(spent))
rig = [json.loads(l) for l in open(os.path.join(A.run_dir, "rig.log")) if l.strip()]
mc = [e for e in rig if e.get("kind") == "model"]
ti, to_ = sum(e["tokens_in_est"] for e in mc), sum(e["tokens_out_est"] for e in mc)
n_emails = len(outreach())
RES["cost_estimate"] = {"label": "ESTIMATE: scripted model bytes/4 token counts, priced as if every call were Sonnet 5.5 (upper bound) and Haiku 5.5",
                        "model_calls": len(mc), "tokens_in": ti, "tokens_out": to_, "emails_sent": n_emails,
                        "per_email_usd_sonnet": round((ti * SONNET[0] + to_ * SONNET[1]) / 1e6 / max(n_emails, 1), 6),
                        "per_email_usd_haiku": round((ti * HAIKU[0] + to_ * HAIKU[1]) / 1e6 / max(n_emails, 1), 6)}
say("  cost estimate: %s" % json.dumps(RES["cost_estimate"]))
st, eg = api("GET", "/v1/system/egress/log?limit=1000")
hosts = {}
for e in eg.get("entries", []):
    if not e.get("system"):
        k = "%s %s %s" % (e["verdict"], e.get("agent"), e["host"])
        hosts[k] = hosts.get(k, 0) + 1
RES["egress"] = hosts
allowed = {k.split()[2] for k in hosts if k.startswith("allow")}
check("only the allowed hosts were reached", allowed <= set(names), json.dumps(hosts))

RES["seconds"] = round(time.time() - T0)
RES["pass"] = all(c["pass"] for c in RES["checks"].values())
json.dump(RES, open(os.path.join(A.run_dir, "results.json"), "w"), indent=1, default=str)
say("\n%s: %d/%d checks" % ("PASS" if RES["pass"] else "FAIL", sum(c["pass"] for c in RES["checks"].values()), len(RES["checks"])))
sys.exit(0 if RES["pass"] else 1)
