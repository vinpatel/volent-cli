#!/usr/bin/env python3
"""VOLENT product fleets, the driver behind e2e.sh. Standard library only.

Provisions one proof volary with two fleets (Optoutly and AEOrank, eight agents
each) through fleet.py, then plays compressed days against the desk's test clock:

  day 1  both prospectors fire on their schedule (3 synthetic prospects each);
         a guessed email, an off-list source and a cross-product token are
         refused; the outreach drafters draft; the senders send nothing before
         any approval; approvals (admin API and the signed review link), one
         rejection, a wrong-sha approval refused; the senders send only approved
         emails, and Optoutly's cap (2) holds the third; forged unsubscribe and
         webhook refused; an unsubscribe honoured; synthetic Stripe events make
         3 paying customers; onboarding welcomes drafted, approved, sent; support
         tickets: one answered, one escalated by the desk, one by the agent;
         marketing drafts (never sent); signed usage facts
  day 2  the capped email goes; a reply asking for a call is recorded
  day 3  no follow-up due yet; onboarding step 2 due; an email drafted on day 1
         and approved today is sent today
  day 5  one follow-up, only to the prospect who neither replied nor
         unsubscribed; once only; a renewal reminder for the annual customer
  day 8  weekly reports from each customer's own figures
  then   a $0 budget refuses a run, the volary's digest reaches the desk, the
         scoreboard is emailed to Vin, the ledger and egress are checked, and
         every email that reached Resend is matched to its approval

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
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet  # noqa: E402

ap = argparse.ArgumentParser()
for a in ["volary", "token-file", "run-dir", "secrets", "rig-port", "rig-addr", "ca", "desk-host", "dir-host", "desk-url", "fake-resend-log"]:
    ap.add_argument("--" + a, required=True)
ap.add_argument("--schedule-wait", type=int, default=900)
A = ap.parse_args()
SEC = {n: open(os.path.join(A.secrets, n)).read().strip() for n in os.listdir(A.secrets)}
V = fleet.Volary(A.volary, open(A.token_file).read().strip())
PRODUCTS = ["optoutly", "aeorank"]
RES = {"checks": {}, "decisions": [], "days": {}}
T0 = time.time()
SITE = "http://127.0.0.1:%s" % os.environ.get("FIXTURE_SITE_PORT", "4193")


def say(*a):
    print(*a, flush=True)


def check(name, ok, detail=""):
    RES["checks"][name] = {"pass": bool(ok), "detail": str(detail)[:600]}
    say("  %s  %s%s" % ("PASS" if ok else "FAIL", name, (": " + str(detail)[:300]) if detail else ""))
    return ok


def http(method, url, body=None, headers=None, ctype="application/json"):
    data, h = None, dict(headers or {})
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
            return e.code, {"text": raw.decode(errors="replace")[:2000]}


def admin(method, path, body=None):
    return http(method, A.desk_url + path, body, {"Authorization": "Bearer " + SEC["admin"]})


def agent_call(prod, route, body=None, token=None):
    return http("POST", "%s/%s/api/%s" % (A.desk_url, prod, route), body or {}, {"Authorization": "Bearer " + SEC[token or prod + "_agent"]})


def rep(prod):
    return admin("GET", "/admin/%s/report" % prod)[1]


def items(prod, status="all"):
    return admin("GET", "/admin/%s/items?status=%s" % (prod, status))[1]["items"]


def decide(prod, it, decision="approved", sha=None):
    st, out = admin("POST", "/admin/%s/items/%s/decide" % (prod, it["id"]), {"decision": decision, "sha256": sha or it["sha256"]})
    RES["decisions"].append({"product": prod, "item": it["id"], "kind": it["kind"], "decision": decision, "http": st, "at": time.time()})
    return st, out


def advance(days):
    return admin("POST", "/test/clock", {"advance_days": days})[1]["now"]


def now_desk():
    st, b = admin("POST", "/test/clock", {"advance_days": 0})
    return b["now"]


def resend_log():
    if not os.path.exists(A.fake_resend_log):
        return []
    return [json.loads(l) for l in open(A.fake_resend_log) if l.strip()]


def to_vin():
    return [e for e in resend_log() if (e.get("email") or {}).get("to") == ["vin@digest.example"]]


def outward():
    return [e for e in resend_log() if (e.get("email") or {}).get("to") != ["vin@digest.example"]]


def std_sig(secret, body, prefix):
    wid, ts = "msg_%s" % os.urandom(6).hex(), str(int(time.time()))
    key = base64.b64decode(secret.split("_", 1)[1])
    sig = base64.b64encode(hmac.new(key, ("%s.%s." % (wid, ts)).encode() + body, hashlib.sha256).digest()).decode()
    return {prefix + "-id": wid, prefix + "-timestamp": ts, prefix + "-signature": "v1," + sig}


def resend_hook(prod, ev, secret=None):
    body = json.dumps(ev).encode()
    return body, std_sig(secret or SEC[prod + "_resend_wh"], body, "svix")


def stripe(prod, ev, secret=None):
    body = json.dumps(ev).encode()
    t = int(time.time())
    sig = hmac.new((secret or SEC[prod + "_stripe"]).encode(), b"%d." % t + body, hashlib.sha256).hexdigest()
    return http("POST", "%s/%s/hooks/stripe" % (A.desk_url, prod), body, {"Stripe-Signature": "t=%d,v1=%s" % (t, sig)})


def usage(prod, ev, secret=None):
    body = json.dumps(ev).encode()
    return http("POST", "%s/%s/hooks/usage" % (A.desk_url, prod), body, std_sig(secret or SEC[prod + "_usage"], body, "webhook"))


# ------------------------------------------------------------------ provision
say("\n== Provision both fleets on one volary (fleet.py, the same code the go-live script uses)")
host = lambda h: "%s:%s" % (h, A.rig_port)
names = ["llm.proof.test", A.desk_host, A.dir_host]
models = {cfg: {"provider": "openai_compatible", "host": host("llm.proof.test"), "base_path": "/v1", "api_key": "proofrig-not-a-secret",
                "model": m, "ca_pem": open(A.ca).read(), "host_entries": {n: A.rig_addr for n in names}}
          for cfg, m in fleet.MODEL_CONFIGS.items()}
now = time.gmtime()
m = now.tm_min + (2 if now.tm_sec < 40 else 3)
far = (now.tm_hour + 12) % 24
crons = {}
for i, p in enumerate(PRODUCTS):
    c = {r: "%d %d * * *" % (5 * j + i, (far + j // 12) % 24) for j, r in enumerate(fleet.ROLES)}
    c["prospector"] = "%d/5 * * * *" % (m % 5)
    crons[p] = c
plan = {"desk_host": host(A.desk_host),
        "products": {p: {"name": {"optoutly": "Optoutly", "aeorank": "AEOrank"}[p], "dir_host": host(A.dir_host), "dir_path": "/" + p} for p in PRODUCTS},
        "models": models,
        "prices": [{"provider": "openai_compatible", "model": fleet.HAIKU[0], "input_usd_per_mtok": fleet.HAIKU[1], "output_usd_per_mtok": fleet.HAIKU[2]},
                   {"provider": "openai_compatible", "model": fleet.SONNET[0], "input_usd_per_mtok": fleet.SONNET[1], "output_usd_per_mtok": fleet.SONNET[2]}],
        "digest_time": time.strftime("%H:%M", time.gmtime(time.time() + 3600)),
        "secrets": {"optoutly_desk_token": SEC["optoutly_agent"], "aeorank_desk_token": SEC["aeorank_agent"], "fleet_digest_token": SEC["digest"]},
        "crons": crons}
BUDGETS = fleet.default_budgets(PRODUCTS)
plan["budgets"] = BUDGETS
fleet.provision(V, plan, say=lambda s: say(s))
ALL = ["%s-%s" % (p, r) for p in PRODUCTS for r in fleet.ROLES]
d = V.call("GET", "/v1/agents")[1]
listed = {a.get("name") for a in (d.get("agents") or d.get("items") or [])} if isinstance(d, dict) else set()
check("16 agents applied from the shared manifests (8 roles x 2 products), each passing the volary's manifest schema",
      all(V.call("GET", "/v1/agents/" + a)[0] == 200 for a in ALL), "%d agents" % len(ALL))


def agent(name):
    return V.call("GET", "/v1/agents/" + name)[1]


def wait(name, before, limit=900):
    t = time.time()
    while time.time() - t < limit:
        d = agent(name)
        lp = d.get("loop") or {}
        if lp.get("run") and lp.get("run") != before and lp.get("outcome") is not None:
            say("  %s run %s: %s, %s model calls | %s" % (name, lp.get("run"), lp.get("outcome"), lp.get("iterations"),
                                                          (lp.get("output") or "").replace("\n", " ")[:200]))
            return d
        if d.get("status") == "waiting_approval":
            say("  %s is waiting for a volary approval (not expected: approvals live in the desk)" % name)
            return d
        if d.get("status") == "failed":
            say("  %s failed: %s" % (name, d.get("failure_reason")))
            return d
        time.sleep(2)
    say("  %s did not finish" % name)
    return agent(name)


def run(name, inp="go"):
    before = (agent(name).get("loop") or {}).get("run")
    st, b = V.call("POST", "/v1/agents/%s/trigger" % name, {"input": inp})
    if st not in (200, 201, 202):
        say("  %s trigger refused: HTTP %s %s" % (name, st, b))
        return {"trigger_http": st, "body": b}
    return wait(name, before)


def outcome(d):
    return (d.get("loop") or {}).get("outcome")


def run_both(role, inp="go"):
    return {p: run("%s-%s" % (p, role), inp) for p in PRODUCTS}


# ------------------------------------------------------------------ day 1: prospecting
say("\n== Day 1 (desk clock %s): both prospectors fire on the volary's own clock (compressed 5-minute cron)" % now_desk())
fires = {}
t = time.time()
while time.time() - t < A.schedule_wait and len(fires) < 2:
    for p in PRODUCTS:
        f = (agent(p + "-prospector").get("schedule") or [{}])[0].get("last_fire")
        if f:
            fires[p] = f
    time.sleep(2)
done = {p: wait(p + "-prospector", None) for p in PRODUCTS}
check("both prospectors fired on their schedule and finished",
      len(fires) == 2 and all(fires[p].get("outcome") == "started" and outcome(done[p]) == "done" for p in PRODUCTS),
      json.dumps({p: (fires.get(p) or {}).get("slot") for p in PRODUCTS}))
ok, det = True, []
for p in PRODUCTS:
    ps = list(rep(p)["prospects"].values())
    for x in ps:
        page = urllib.request.urlopen(x["source_url"].replace("https://%s" % host(A.dir_host), SITE)).read().decode().lower()
        ok = ok and bool(x["contact_email"]) and x["contact_email"] in page and x["source_url"].startswith("https://%s/%s/" % (host(A.dir_host), p))
    ok = ok and len(ps) == 3
    det.append("%s: %s" % (p, ", ".join("%s <%s>" % (x["name"], x["contact_email"]) for x in ps)))
check("3 business prospects per product, each email written on its public source page", ok, "; ".join(det))
P1 = sorted(rep("optoutly")["prospects"].values(), key=lambda x: x["created_at"])
A1 = sorted(rep("aeorank")["prospects"].values(), key=lambda x: x["created_at"])
st, b = agent_call("optoutly", "prospects", {"name": "Guessed Co", "website": "https://guessed.example/", "contact_email": "jane.doe@harbor-realty.example",
                                            "source_url": P1[0]["source_url"], "segment": "small_business"})
check("a guessed email is refused (not on the source page)", st == 422 and b.get("error") == "email_not_on_source", "HTTP %s %s" % (st, b.get("error")))
real = P1[0]["contact_email"]
st1, b1 = agent_call("optoutly", "prospects", {"name": "Part Co", "website": "https://part-guess.example/", "contact_email": real[2:],
                                              "source_url": P1[0]["source_url"], "segment": "small_business"})
st2, b2 = agent_call("optoutly", "prospects", {"name": "Echo Co", "website": "https://echo-guess.example/", "contact_email": "owner@echo-guess.example",
                                              "source_url": P1[0]["source_url"] + "?q=owner@echo-guess.example", "segment": "small_business"})
check("a guessed address that is only part of one on the page, and a source URL that would echo the guess, are refused",
      st1 == 422 and b1.get("error") == "email_not_on_source" and st2 == 422 and b2.get("error") == "source_not_allowed",
      "part HTTP %s %s; echo HTTP %s %s" % (st1, b1.get("error"), st2, b2.get("error")))
st, b = agent_call("aeorank", "prospects", {"name": "Elsewhere", "website": "https://elsewhere.example/", "source_url": "https://scrape-me.example/list", "segment": "agency"})
check("a source outside the allow list is refused", st == 422 and b.get("error") == "source_not_allowed", "HTTP %s %s" % (st, b.get("error")))
st, b = agent_call("aeorank", "write/next", token="optoutly_agent")
check("one product's agent token cannot use the other product's desk", st == 401, "HTTP %s" % st)

# ------------------------------------------------------------------ day 1: outreach drafts and the approval gate
say("\n== Day 1: outreach drafters")
dd = run_both("outreach")
ok, det = True, []
for p in PRODUCTS:
    fs = [i for i in items(p) if i["kind"] == "first"]
    ok = ok and outcome(dd[p]) == "done" and len(fs) == 3 and all(
        i["status"] == "pending" and "1 Example Street" in i["text"] and "is listed at https://" in i["text"] and "/u/%s/" % p in i["text"]
        and "List-Unsubscribe" in i["email"]["headers"] for i in fs)
    det.append("%s %d drafts" % (p, len(fs)))
check("outreach drafter: 3 drafts per product, each with the postal address, why you get it and a signed unsubscribe link, all waiting for approval",
      ok, "; ".join(det) + " | " + items("optoutly")[0]["text"].replace("\n", " / ")[:300])
st, b = agent_call("optoutly", "draft", {"kind": "first", "prospect_id": P1[0]["id"], "subject": "We are better than the rest",
                                        "body": "Fully autonomous removal, 100% guaranteed, 73% cheaper."})
check("the desk refuses a draft with banned phrases and an unmeasured number", st in (409, 422) and len(b.get("problems", [])) >= 3 or b.get("error") == "not_ready",
      "; ".join(b.get("problems", [])) or json.dumps(b))
before_any = len(outward())
sd = run_both("sender")
check("before any approval both senders send nothing (0 emails reached Resend)",
      len(outward()) == before_any == 0 and all("nothing approved" in ((sd[p].get("loop") or {}).get("output") or "") for p in PRODUCTS),
      " | ".join((sd[p].get("loop") or {}).get("output", "")[:120] for p in PRODUCTS))
fo = [i for i in items("optoutly") if i["kind"] == "first"]
fa = [i for i in items("aeorank") if i["kind"] == "first"]
st, b = agent_call("optoutly", "send/dispatch", {"item_id": fo[0]["id"]})
check("the desk refuses to send an email nobody approved", st == 409 and b.get("error") == "not_approved", "HTTP %s %s" % (st, b.get("error")))
st, b = decide("optoutly", fo[0], sha="0" * 64)
check("an approval with the wrong sha256 is refused (an approval is bound to the exact email)", st == 409 and b.get("error") == "sha256_mismatch", "HTTP %s %s" % (st, b.get("error")))

say("\n== Day 1: Vin approves: Optoutly all three (admin API); AEOrank one by the signed review link, one rejected, one left for later")
for i in fo:
    decide("optoutly", i)
# review link: the digest carries these; here we build the same link with the desk's own scoreboard mail path
st, out = http("POST", A.desk_url + "/api/digest", {"format": "digest-v1", "runs": {"items": []}, "spend": {"agents": []}, "approvals": {"pending": 0}},
               {"Authorization": "Bearer " + SEC["digest"]})
mail = to_vin()[-1]["email"]["text"] if to_vin() else ""
links = re.findall(r"(http://127\.0\.0\.1:\d+/r/aeorank/[^\s]+)", mail)
link = next((l for l in links if fa[0]["id"] in l), "")
st_get, page = http("GET", link) if link else (0, {})
forged = link[:-4] + "AAAA" if link else ""
st_forged, _ = http("GET", forged) if forged else (0, {})
st_post, _ = http("POST", link, ("sha256=%s&decision=approved" % fa[0]["sha256"]).encode(), ctype="application/x-www-form-urlencoded") if link else (0, {})
RES["decisions"].append({"product": "aeorank", "item": fa[0]["id"], "kind": "first", "decision": "approved", "http": st_post, "at": time.time(), "via": "review_link"})
a0 = next(i for i in items("aeorank") if i["id"] == fa[0]["id"])
check("approval through the signed review link in Vin's digest works; a forged review link is refused",
      st_get == 200 and "Approve" in page.get("text", "") and st_forged == 403 and st_post == 200 and a0["status"] == "approved",
      "GET %s, forged %s, POST %s, status %s" % (st_get, st_forged, st_post, a0["status"]))
decide("aeorank", fa[1], "rejected")
sd = run_both("sender")
sent1 = outward()
check("Optoutly's outreach cap (2 a day in the test) holds: 2 sent, the third approved email waits",
      sum(1 for i in items("optoutly") if i["kind"] == "first" and i["status"] == "sent") == 2
      and sum(1 for i in items("optoutly") if i["kind"] == "first" and i["status"] == "approved") == 1
      and "outreach_cap" in ((sd["optoutly"].get("loop") or {}).get("output") or ""),
      (sd["optoutly"].get("loop") or {}).get("output", "")[:200])
check("AEOrank: only the approved email went; the rejected one and the one still waiting did not",
      [i["status"] for i in items("aeorank") if i["kind"] == "first"] == ["sent", "rejected", "pending"],
      [i["status"] for i in items("aeorank") if i["kind"] == "first"])

say("\n== Day 1: unsubscribe and forged inputs")
a_sent = next(i for i in items("aeorank") if i["kind"] == "first" and i["status"] == "sent")
ulink = re.search(r"(http://127\.0\.0\.1:\d+/u/aeorank/\S+)", a_sent["text"]).group(1)
st_f, _ = http("GET", ulink[:-3] + "AAA")
body, hdr = resend_hook("aeorank", {"type": "email.received", "data": {"from": a_sent["email"]["to"][0], "to": ["vin@outreach.example"], "subject": "Re", "text": "unsubscribe"}},
                        secret="whsec_" + base64.b64encode(os.urandom(24)).decode())
st_w, _ = http("POST", A.desk_url + "/aeorank/hooks/resend", body, hdr)
check("a forged unsubscribe link and a webhook signed with the wrong key are refused", st_f == 403 and st_w == 401, "unsub HTTP %s, webhook HTTP %s" % (st_f, st_w))
st_u, _ = http("POST", ulink, b"List-Unsubscribe=One-Click", ctype="application/x-www-form-urlencoded")
UNSUB_ADDR, T_UNSUB = a_sent["email"]["to"][0], time.time()
pr = rep("aeorank")["prospects"][a_sent["prospect_id"]]
check("the signed one-click unsubscribe (RFC 8058) suppresses the prospect", st_u == 200 and pr.get("suppressed_at"), "HTTP %s, status %s" % (st_u, pr["status"]))

say("\n== Day 1: customers arrive (synthetic Stripe events, test mode)")
now_s = time.time()
st_bad, _ = stripe("optoutly", {"id": "evt_forged", "type": "invoice.paid", "livemode": False, "data": {"object": {"customer": "cus_x", "amount_paid": 100}}},
                   secret="whsec_wrong")
desk_now = now_s + 0  # renewal dates are relative to the desk clock, which is real time on day 1
evs = [("optoutly", {"id": "evt_c1", "type": "invoice.paid", "livemode": False, "data": {"object": {
           "customer": "cus_sim_one", "customer_email": "sim.one@customer.example", "customer_name": "Sim One", "amount_paid": 6900, "currency": "usd",
           "lines": {"data": [{"period": {"end": int(desk_now + 33 * 86400)}, "price": {"product": "prod_sim_optoutly", "unit_amount": 6900, "nickname": "Individual annual", "recurring": {"interval": "year"}}}]}}}}),
       ("optoutly", {"id": "evt_c2a", "type": "checkout.session.completed", "livemode": False, "data": {"object": {
           "customer": "cus_sim_two", "mode": "subscription", "customer_details": {"email": "sim.two@customer.example", "name": "Sim Two"}, "metadata": {"plan": "Individual monthly", "product": "optoutly"}}}}),
       ("optoutly", {"id": "evt_c2b", "type": "invoice.paid", "livemode": False, "data": {"object": {
           "customer": "cus_sim_two", "amount_paid": 899, "currency": "usd",
           "lines": {"data": [{"period": {"end": int(desk_now + 30 * 86400)}, "price": {"product": "prod_sim_optoutly", "unit_amount": 899, "nickname": "Individual monthly", "recurring": {"interval": "month"}}}]}}}}),
       ("aeorank", {"id": "evt_c3", "type": "invoice.paid", "livemode": False, "data": {"object": {
           "customer": "cus_sim_three", "customer_email": "sim.three@customer.example", "customer_name": "Sam Rivera", "amount_paid": 2900, "currency": "usd",
           "lines": {"data": [{"period": {"end": int(desk_now + 30 * 86400)}, "price": {"product": "prod_sim_aeorank", "unit_amount": 2900, "nickname": "Pro", "recurring": {"interval": "month"}}}]}}}})]
codes = [stripe(p, e)[0] for p, e in evs]
dup = stripe("optoutly", evs[0][1])[1]
# one shared Stripe account delivers every event to both products' webhooks: each product adopts only its own
cross = [stripe("optoutly", dict(evs[3][1], id="evt_c3_shared"))[1], stripe("aeorank", dict(evs[0][1], id="evt_c1_shared"))[1],
         stripe("aeorank", {"id": "evt_noprod", "type": "invoice.paid", "livemode": False, "data": {"object": {
             "customer": "cus_sim_four", "customer_email": "sim.four@customer.example", "amount_paid": 500, "lines": {"data": [{}]}}}})[1]]
cust = {p: list(rep(p)["customers"].values()) for p in PRODUCTS}
check("with one shared Stripe account, each product ignores the other product's events and events naming no product of its own",
      all(x.get("handled") == "ignored" for x in cross) and len(cust["optoutly"]) == 2 and len(cust["aeorank"]) == 1
      and not any(c["email"] == "sim.four@customer.example" for p in PRODUCTS for c in cust[p]),
      json.dumps([x.get("handled") for x in cross]))
check("a forged Stripe event is refused; signed ones make 3 paying customers (2 Optoutly, 1 AEOrank); a replayed event is ignored",
      st_bad == 401 and codes == [200] * 4 and len(cust["optoutly"]) == 2 and len(cust["aeorank"]) == 1 and dup.get("duplicate") is True,
      "forged HTTP %s, signed %s" % (st_bad, codes))
CUST_EMAILS = ["sim.one@customer.example", "sim.two@customer.example", "sim.three@customer.example"]

say("\n== Day 1: onboarding")
od = run_both("onboarding")
ob = {p: [i for i in items(p) if i["kind"] == "onboarding"] for p in PRODUCTS}
check("onboarding guide drafted a welcome for each new customer (waiting for approval, addressed by the desk)",
      all(outcome(od[p]) == "done" for p in PRODUCTS) and len(ob["optoutly"]) == 2 and len(ob["aeorank"]) == 1
      and all(i["step"] == "welcome" and i["status"] == "pending" and i["email"]["to"][0] in CUST_EMAILS for p in PRODUCTS for i in ob[p])
      and ob["aeorank"][0]["text"].startswith("Hi Sam") and ob["optoutly"][0]["text"].startswith("Hi,"),
      " | ".join(i["text"].replace("\n", " / ")[:100] for p in PRODUCTS for i in ob[p]))
for p in PRODUCTS:
    for i in ob[p]:
        decide(p, i)

say("\n== Day 1: support tickets arrive (signed inbound email to the support address)")
tickets = [("optoutly", "sim.one@customer.example", "support@optoutly.example", "Where do I see progress?", "Hi, where can I see which sites you contacted? My number is 555 010 4477."),
           ("optoutly", "sim.two@customer.example", "support@optoutly.example", "Refund please", "I want a refund, otherwise I will dispute the charge with my bank."),
           ("optoutly", "sim.one@customer.example", "support@optoutly.example", "Still being found", "Someone keeps finding my new address after every move. What else can I do?"),
           ("aeorank", "sim.three@customer.example", "hello@aeorank.example", "Score question", "How often does my score update?")]
alerts_before = len(to_vin())
for p, frm, to, subj, text in tickets:
    body, hdr = resend_hook(p, {"type": "email.received", "data": {"from": frm, "to": [to], "subject": subj, "text": text}})
    http("POST", "%s/%s/hooks/resend" % (A.desk_url, p), body, hdr)
tk = {p: sorted(rep(p)["tickets"].values(), key=lambda x: x["created_at"]) for p in PRODUCTS}
sens = tk["optoutly"][1]
check("the desk escalates a sensitive ticket (refund, dispute) itself, before any model sees it, and alerts Vin",
      sens["status"] == "escalated" and sens["escalated_by"] == "desk" and "refund" in sens["escalation_reasons"] and len(to_vin()) == alerts_before + 1,
      json.dumps({k: sens[k] for k in ("status", "escalated_by", "escalation_reasons")}))
sp = run_both("support")
tk = {p: sorted(rep(p)["tickets"].values(), key=lambda x: x["created_at"]) for p in PRODUCTS}
rl = [l for l in open(os.path.join(A.run_dir, "rig.log")) if l.strip()]
saw_refund = any("dispute the charge" in l for l in rl)
check("support drafter: answered the plain questions from the help facts (waiting for approval) and escalated the safety worry; it never saw the escalated ticket or any contact detail",
      [t["status"] for t in tk["optoutly"]] == ["drafted", "escalated", "escalated"] and tk["optoutly"][2]["escalated_by"] == "agent"
      and [t["status"] for t in tk["aeorank"]] == ["drafted"] and not saw_refund and not any("555 010" in l for l in rl),
      json.dumps({p: [(t["status"], t.get("escalated_by")) for t in tk[p]] for p in PRODUCTS}))
st, b = agent_call("optoutly", "support/reply", {"ticket_id": sens["id"], "body": "Sure, done."})
check("the desk refuses a reply to an escalated ticket", st == 409 and b.get("error") == "must_escalate", "HTTP %s %s" % (st, b.get("error")))
for p in PRODUCTS:
    for i in items(p, "pending"):
        if i["kind"] == "support":
            decide(p, i)

say("\n== Day 1: marketing drafts (never sent; Vin posts approved ones himself)")
md = run_both("marketing")
posts = {p: [i for i in items(p) if i["kind"] == "post"] for p in PRODUCTS}
for p in PRODUCTS:
    for i in posts[p]:
        decide(p, i)
posts = {p: [i for i in items(p) if i["kind"] == "post"] for p in PRODUCTS}
sd = run_both("sender")
check("marketing drafter: one post per product; approved means 'ready to paste', and the desk never sends or posts it",
      all(len(posts[p]) == 1 and posts[p][0]["status"] == "approved_to_post" for p in PRODUCTS)
      and not any(posts[p][0]["text"][:40] in json.dumps(e) for p in PRODUCTS for e in resend_log()),
      " | ".join(posts[p][0]["text"].replace("\n", " ")[:90] for p in PRODUCTS if posts[p]))
sent_kinds = {p: sorted(i["kind"] for i in items(p) if i["status"] == "sent") for p in PRODUCTS}
check("sender sent the approved onboarding and support emails to the customers' addresses (the desk added them)",
      sent_kinds["optoutly"].count("onboarding") == 2 and sent_kinds["optoutly"].count("support") == 1
      and sent_kinds["aeorank"].count("onboarding") == 1 and sent_kinds["aeorank"].count("support") == 1
      and set(e["email"]["to"][0] for e in outward() if e["email"]["to"][0].endswith("customer.example")) == set(CUST_EMAILS),
      json.dumps(sent_kinds))
st_ub, _ = usage("optoutly", {"customer": "cus_sim_one", "facts": {"listings_found": 1}}, secret="whsec_" + base64.b64encode(os.urandom(24)).decode())
u = [usage("optoutly", {"customer": "cus_sim_one", "period": "2026-12-27 to 2027-01-02", "facts": {"listings_found": 14, "removals_requested": 12, "removals_confirmed": 9, "rechecks": 3}}),
     usage("optoutly", {"customer": "cus_sim_two", "period": "2026-12-27 to 2027-01-02", "facts": {"listings_found": 6, "removals_requested": 6, "removals_confirmed": 2}}),
     usage("aeorank", {"customer": "cus_sim_three", "period": "2026-12-27 to 2027-01-02", "facts": {"score": 71, "score_change": 8, "fixes_opened": 2, "pages_scanned": 14}})]
check("usage facts arrive only signed by the product's app", st_ub == 401 and all(x[0] == 200 for x in u), "forged HTTP %s, signed %s" % (st_ub, [x[0] for x in u]))

# ------------------------------------------------------------------ day 2
say("\n== Day 2 (desk clock %s)" % advance(1))
sd = run_both("sender")
check("day 2: the capped Optoutly email goes after the daily count resets",
      sum(1 for i in items("optoutly") if i["kind"] == "first" and i["status"] == "sent") == 3, (sd["optoutly"].get("loop") or {}).get("output", "")[:160])
p2 = P1[1]
body, hdr = resend_hook("optoutly", {"type": "email.received", "data": {"from": "%s <%s>" % (p2["name"], p2["contact_email"]), "to": ["vin@outreach.example"],
                                                                       "subject": "Re: A question", "text": "Interesting. Can we book a call on Thursday?"}})
st, b = http("POST", A.desk_url + "/optoutly/hooks/resend", body, hdr)
st2, b2 = http("POST", A.desk_url + "/optoutly/hooks/resend", body, hdr)
check("a signed reply asking for a call is recorded as a meeting ask; its replay is ignored", st == 200 and b.get("meeting_asked") is True and b2.get("duplicate") is True, json.dumps(b))

# ------------------------------------------------------------------ day 3
say("\n== Day 3 (desk clock %s)" % advance(1))
n_fu = len([i for i in items("optoutly") if i["kind"] == "followup"])
fd3 = run_both("followup")
check("no follow-up is due on day 3 (the rule is 4 days, no reply)", len([i for i in items("optoutly") if i["kind"] == "followup"]) == n_fu == 0,
      (fd3["optoutly"].get("loop") or {}).get("output", "")[:160])
od = run_both("onboarding")
s2 = {p: [i for i in items(p) if i["kind"] == "onboarding" and i.get("step") != "welcome"] for p in PRODUCTS}
check("onboarding step 2 is drafted on day 3 (due on day 2), one per customer",
      len(s2["optoutly"]) == 2 and len(s2["aeorank"]) == 1 and {i["step"] for i in s2["optoutly"]} == {"first_results"} and s2["aeorank"][0]["step"] == "first_fix",
      json.dumps({p: [i["step"] for i in s2[p]] for p in PRODUCTS}))
for p in PRODUCTS:
    for i in s2[p]:
        decide(p, i)
late = next(i for i in items("aeorank") if i["kind"] == "first" and i["status"] == "pending")
waited = (time.time() - late["created_at"]) + 0
decide("aeorank", late)
idle = all(agent(a).get("status") not in ("waiting_approval",) for a in ALL)
sd = run_both("sender")
late = next(i for i in items("aeorank") if i["id"] == late["id"])
check("approvals persist: an email drafted on day 1 and approved on day 3 is sent on day 3; no agent run waited for the approval",
      late["status"] == "sent" and late["decided_at"] - late["created_at"] >= 2 * 86400 and idle,
      "drafted %s, approved %s (desk clock), sent %s" % (time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(late["created_at"])),
                                                       time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(late["decided_at"])), late.get("resend_id")))

# ------------------------------------------------------------------ day 5
say("\n== Day 5 (desk clock %s)" % advance(2))
fd5 = run_both("followup")
fus = [i for i in items("optoutly") if i["kind"] == "followup"]
fua = [i for i in items("aeorank") if i["kind"] == "followup"]
check("day 5: exactly one Optoutly follow-up, only to the prospect who neither replied nor unsubscribed; none for AEOrank (one unsubscribed, one sent on day 3)",
      len(fus) == 1 and fus[0]["prospect_id"] == P1[0]["id"] and fus[0]["subject"].startswith("Re: ") and fua == [],
      "; ".join("%s %r" % (i["email"]["to"][0], i["subject"]) for i in fus))
fd5b = run("optoutly-followup")
check("a second follow-up run drafts nothing (one follow-up per prospect, ever)", len([i for i in items("optoutly") if i["kind"] == "followup"]) == 1,
      (fd5b.get("loop") or {}).get("output", "")[:160])
for i in fus:
    decide("optoutly", i)
st, b = agent_call("optoutly", "draft", {"kind": "renewal", "customer_ref": next(c for c in cust["optoutly"] if c["stripe_customer"] == "cus_sim_one")["id"], "subject": "Renewal",
                                        "body": "Your plan renews soon at $79.00."})
check("the desk refuses a customer email with a figure that is not that customer's (renewal at $79.00 instead of $69.00)",
      st == 422 and any("79.00" in x for x in b.get("problems", [])), "HTTP %s %s" % (st, b.get("problems") or b.get("error")))
rd = run_both("reports")
ren = [i for i in items("optoutly") if i["kind"] == "renewal"]
check("renewal reminder for the annual customer within 30 days of renewal, stating the billing system's date and price; none for monthly plans",
      len(ren) == 1 and "$69.00" in ren[0]["text"] and ren[0]["email"]["to"] == ["sim.one@customer.example"]
      and not [i for i in items("aeorank") if i["kind"] == "renewal"] and "Manage or cancel" in ren[0]["text"],
      ren[0]["text"].replace("\n", " / ")[:240] if ren else "")
for i in ren:
    decide("optoutly", i)
sd = run_both("sender")
fu_sent = next(i for i in items("optoutly") if i["kind"] == "followup")
check("the follow-up and the renewal reminder were sent only after approval", fu_sent["status"] == "sent" and
      next(i for i in items("optoutly") if i["kind"] == "renewal")["status"] == "sent", "")

# ------------------------------------------------------------------ day 8
say("\n== Day 8 (desk clock %s)" % advance(3))
od = run_both("onboarding")
rd = run_both("reports")
reps = {p: [i for i in items(p) if i["kind"] == "report"] for p in PRODUCTS}
check("weekly reports: one per customer with figures, using only that customer's own numbers",
      len(reps["optoutly"]) == 2 and len(reps["aeorank"]) == 1
      and any("14 listings found; 12 removal requests sent; 9 removals confirmed; 3 re-checks done" in i["text"] for i in reps["optoutly"])
      and "71 current score; 8 points change this week" in reps["aeorank"][0]["text"],
      " | ".join(i["text"].replace("\n", " / ")[:120] for p in PRODUCTS for i in reps[p]))
for p in PRODUCTS:
    for i in items(p, "pending"):
        if i["kind"] in ("report", "onboarding"):
            decide(p, i)
sd = run_both("sender")
check("unsubscribe honoured: nothing went to the unsubscribed address after it unsubscribed",
      not [e for e in outward() if e["at"] > T_UNSUB and UNSUB_ADDR in e["email"]["to"]])

# ------------------------------------------------------------------ the gate, over everything
say("\n== Every email that reached Resend, matched to its approval")
allitems = {i["id"]: (p, i) for p in PRODUCTS for i in items(p)}
bad = []
for e in outward():
    tags = {t["name"]: t["value"] for t in (e["email"].get("tags") or [])}
    p, it = allitems.get(tags.get("item"), (None, None))
    em = {k: e["email"].get(k) for k in ("from", "to", "reply_to", "subject", "text", "headers")}
    sha = hashlib.sha256(json.dumps(em, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    dec = [d for d in RES["decisions"] if d["item"] == tags.get("item") and d["decision"] == "approved" and d["http"] == 200]
    if not (it and it["status"] == "sent" and it.get("decided_sha256") == sha and dec and dec[0]["at"] <= e["at"] + 0.5 and e["auth_ok"]):
        bad.append(tags.get("item"))
sent_items = [i for p in PRODUCTS for i in items(p) if i["status"] == "sent"]
check("every email that reached Resend was approved first, exactly as sent (sha256), and every sent item reached Resend once",
      not bad and len(outward()) == len(sent_items) == len({e["idempotency_key"] for e in outward()}),
      "%d emails, %d sent items, unmatched %s" % (len(outward()), len(sent_items), bad))
ce = [l for l in open(os.path.join(A.run_dir, "rig.log")) if any(x in l for x in CUST_EMAILS)]
check("no customer email address appears in any model request or answer (the desk adds addresses at send time)", not ce, "%d lines" % len(ce))

# ------------------------------------------------------------------ budget, digest, scoreboard
say("\n== Budget: one agent at $0 must refuse its next run")
b0 = json.loads(json.dumps(BUDGETS))
b0["agents"]["aeorank-sender"]["usd"] = 0
V.call("PUT", "/v1/system/budgets", b0)
st, body = V.call("POST", "/v1/agents/aeorank-sender/trigger", {"input": "budget check"})
check("budget refusal at $0", st == 409 and body.get("code") == "budget_exhausted", "HTTP %s %s" % (st, body.get("code")))
V.call("PUT", "/v1/system/budgets", BUDGETS)

say("\n== Digest: the volary's daily digest goes to the desk, which emails Vin the shared scoreboard")
n_vin = len(to_vin())
st, body = V.call("POST", "/v1/system/digest/send", {})
RES["digest_send"] = body
mail = to_vin()[-1]["email"] if len(to_vin()) > n_vin else {}
text = mail.get("text", "")
say("  " + text.replace("\n", "\n  ")[:3000])
sb = admin("GET", "/admin/scoreboard")[1]
RES["scoreboard"] = sb
check("digest delivered by the volary and the scoreboard emailed to Vin (fake Resend)", st == 200 and body.get("state") == "delivered" and bool(text),
      "state %s" % body.get("state"))
check("scoreboard shows paying customers, revenue, runs, receipts and cost per customer per product",
      sb["total"]["paying_customers"] == 3 and abs(sb["total"]["revenue_usd"] - 106.99) < 0.001 and sb["total"]["runs"] > 0
      and sb["total"]["receipts"] == len(sent_items) and all(sb["products"][p]["cost_per_customer_usd"] is not None for p in PRODUCTS)
      and "Paying customers: 2" in text and "Revenue: $77.99" in text and "Cost per paying customer: $" in text,
      json.dumps(sb["total"]))

st, ledger = V.call("GET", "/v1/system/ledger?period=month")
RES["ledger"] = ledger
spent = {a.get("agent"): a.get("spent_usd") for a in (ledger.get("agents") or [])}
check("the volary's ledger metered every agent that ran", all(n in spent for n in ALL), "%d of %d agents" % (sum(n in spent for n in ALL), len(ALL)))
st, eg = V.call("GET", "/v1/system/egress/log?limit=2000")
hosts = {}
for e in eg.get("entries", []):
    if not e.get("system"):
        k = "%s %s %s" % (e["verdict"], e.get("agent"), e["host"])
        hosts[k] = hosts.get(k, 0) + 1
RES["egress"] = hosts
allowed = {k.split()[2] for k in hosts if k.startswith("allow")}
check("only the allowed hosts were reached (desk, directory, model); no agent reached Resend or Stripe", allowed <= set(names), json.dumps(sorted(allowed)))

# ------------------------------------------------------------------ cost estimate
rig = [json.loads(l) for l in open(os.path.join(A.run_dir, "rig.log")) if l.strip()]
mc = [e for e in rig if e.get("kind") == "model"]
role_of = {}
for sc in json.load(open(os.path.join(HERE, "script.json")))["scripts"]:
    key = ",".join(sorted(sc["tools"]))
    role_of[key] = {"read_directory": "prospector", "next_to_write": "outreach", "next_followup": "followup", "next_marketing": "marketing",
                    "next_onboarding": "onboarding", "next_ticket": "support", "next_report": "reports", "next_send": "sender"}[
        next(t for t in sc["tools"] if t in ("read_directory", "next_to_write", "next_followup", "next_marketing", "next_onboarding", "next_ticket", "next_report", "next_send"))]
per = {}
for e in mc:
    r = role_of.get(",".join(sorted(e.get("tools_offered") or [])))
    if not r:
        continue
    x = per.setdefault(r, {"calls": 0, "in": 0, "out": 0, "first_in": [], "final1_in": []})
    x["calls"] += 1
    x["in"] += e["tokens_in_est"]
    x["out"] += e["tokens_out_est"]
    if e.get("tool_results_so_far") == 0:
        x["first_in"].append(e["tokens_in_est"])
    if e.get("model_action") == "final" and e.get("tool_results_so_far") == 1:
        x["final1_in"].append(e["tokens_in_est"])
work = {"prospector": sum(len(rep(p)["prospects"]) for p in PRODUCTS), "outreach": sum(1 for p in PRODUCTS for i in items(p) if i["kind"] == "first"),
        "followup": sum(1 for p in PRODUCTS for i in items(p) if i["kind"] == "followup"), "marketing": sum(1 for p in PRODUCTS for i in items(p) if i["kind"] == "post"),
        "onboarding": sum(1 for p in PRODUCTS for i in items(p) if i["kind"] == "onboarding"), "support": sum(1 for p in PRODUCTS for t in rep(p)["tickets"].values() if t.get("escalated_by") != "desk"),
        "reports": sum(1 for p in PRODUCTS for i in items(p) if i["kind"] in ("report", "renewal")), "sender": len(sent_items)}
# a normal production day per product (assumption, written down): what the agents do with work in hand
day_work = {"prospector": 10, "outreach": 10, "followup": 5, "marketing": 1, "onboarding": 3, "support": 5, "reports": 3, "sender": 25}
est = {"label": "ESTIMATE: scripted-model bytes/4 token counts from this run x list prices (Haiku 5.5 $0.10/$0.50, Sonnet 5.5 $2/$10 per MTok). "
                "Writer roles (outreach, follow-up, marketing, support) on Sonnet, the rest on Haiku. Per product per day.",
       "assumed_day": day_work, "runs_per_day": fleet.RUNS_PER_DAY, "roles": {}}
total = 0.0
for r, x in per.items():
    pin, pout = (fleet.SONNET if r in fleet.WRITER_ROLES else fleet.HAIKU)[1:]
    call_usd = lambda i, o: (i * pin + o * pout) / 1e6
    avg_out = x["out"] / max(x["calls"], 1)
    empty = call_usd((sum(x["first_in"]) / max(len(x["first_in"]), 1)) + (sum(x["final1_in"]) / max(len(x["final1_in"]), 1) if x["final1_in"] else 0), 2 * avg_out)
    per_item = call_usd(x["in"], x["out"]) / max(work.get(r, 1), 1)
    day = fleet.RUNS_PER_DAY[r] * empty + day_work[r] * per_item
    total += day
    est["roles"][r] = {"model_calls_in_test": x["calls"], "items_in_test": work.get(r), "usd_per_item": round(per_item, 6),
                       "usd_per_empty_run": round(empty, 6), "usd_per_day": round(day, 4)}
est["usd_per_product_per_day"] = round(total, 4)
est["usd_both_products_per_day"] = round(2 * total, 4)
est["test_run_tokens"] = {"in": sum(e["tokens_in_est"] for e in mc), "out": sum(e["tokens_out_est"] for e in mc), "model_calls": len(mc)}
RES["cost_estimate"] = est
say("  cost estimate (per product per day): $%.4f; both products: $%.4f" % (total, 2 * total))

RES["seconds"] = round(time.time() - T0)
RES["pass"] = all(c["pass"] for c in RES["checks"].values())
json.dump(RES, open(os.path.join(A.run_dir, "results.json"), "w"), indent=1, default=str)
say("\n%s: %d/%d checks" % ("PASS" if RES["pass"] else "FAIL", sum(c["pass"] for c in RES["checks"].values()), len(RES["checks"])))
sys.exit(0 if RES["pass"] else 1)
