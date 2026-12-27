#!/usr/bin/env python3
"""The fleet desk: shared state, rules and the outbox for the agent fleets that run
a product's daily business on VOLENT (prospecting, outreach, marketing drafts,
onboarding, support, weekly reports, renewal reminders) and one shared daily
scoreboard across products.

Standard library only. State is files, one directory per product (production:
/data/fleet/<product>/state.json, written atomically, and events.jsonl, append
only). No database.

Why a desk. A volary runs no host code and has no file tool, so agents keep
shared state here and reach it through authenticated `http` tools. The desk also
holds every rule a model must not be trusted with:

  - prospects only from allowed public sources, and a contact email only if it
    is written on its source page (never guessed);
  - draft lint: banned phrases, and no number that is not a measured, dated
    fact (or, in a customer email, one of that customer's own figures);
  - a prospect's own score (AEOrank): before an outreach draft, the desk runs
    aeorank-cli on the prospect's public site and records the score and the 3
    lowest failing checks as that prospect's facts, with the scan time and tool
    version. A draft may quote only those. No successful scan, no score line.
    The scan's every request goes through the desk's egress gate (GET only,
    https, only the prospect's own host as written on its public source page,
    no private addresses); the CLI opens no connection of its own;
  - the CAN-SPAM footer (postal address, why you get this, signed unsubscribe
    link, List-Unsubscribe one-click), and no draft while the postal address is
    still the placeholder POSTAL_ADDRESS_TODO;
  - THE OUTBOX. Nothing leaves without a person's approval of that exact email.
    Every draft waits in the outbox, for days if need be: approvals are not tied
    to a run, so the volary's one-hour run limit no longer matters. An approval
    is bound to the sha256 of the email as it will be sent; the desk recomputes
    it at send time and refuses anything that changed. The sender agent asks for
    the next approved email and the desk sends it through Resend. The Resend key
    lives only here, never on the volary.
  - daily caps (outreach and customer email, separately), the suppression list,
    one follow-up only and never after a reply;
  - customer contact details never reach a model: agents see a customer
    reference, the desk adds the address when it sends;
  - support: sensitive tickets (money, legal, privacy requests, safety, account
    security) are escalated to a person by the desk before any model sees them,
    and the support agent may escalate anything else;
  - signed webhooks: Resend (Svix), Stripe (Stripe-Signature) and the
    product's usage feed (Standard Webhooks).

Secrets come from the environment, rules from JSON files:
  FLEET_DESK_ADMIN_TOKEN          Vin's admin API (approvals, report, scoreboard)
  FLEET_DESK_DIGEST_TOKEN         the volary's daily digest
  FLEET_DESK_LINK_SECRET          HMAC key: unsubscribe and review links
  FLEET_DESK_RESEND_KEY           Resend key: the outbox and the scoreboard email
  FLEET_<P>_AGENT_TOKEN           product P's agents (P = product id, upper case)
  FLEET_<P>_RESEND_WEBHOOK_SECRET whsec_... of P's Resend webhook (replies, support)
  FLEET_<P>_STRIPE_WEBHOOK_SECRET whsec_... of P's Stripe webhook (customers, revenue)
  FLEET_<P>_USAGE_HOOK_SECRET     whsec_... P's app signs usage facts with this
  --config desk.json              see desk.example.json and products/*.json

Run:  python3 -I fleet_desk.py serve --data /data/fleet --config desk.json --port 4091
      python3 -I fleet_desk.py export --data /data/fleet --product aeorank > crm.csv
"""
import argparse
import base64
import csv
import hashlib
import hmac
import html
import http.client
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
DAY = 86400
WEBHOOK_WINDOW_S = 300
REVIEW_LINK_DAYS = 14
NUM = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"(?<!\w)(?:\+?\d[\d ().-]{7,}\d)(?!\w)")
OUTREACH = ("first", "followup")
CUSTOMER = ("onboarding", "report", "renewal")
KINDS = OUTREACH + CUSTOMER + ("support", "post")
PLACEHOLDER_POSTAL = "POSTAL_ADDRESS_TODO"
# A score claim in a draft: "47/100", "47 out of 100", "scored 47", "score of 47", "47 points".
SCORE_CLAIM = re.compile(r"(?<![\w.])(\d+)\s*(?:/\s*100\b|out of 100\b|points?\b)"
                         r"|\bscor(?:e|ed|es|ing)\b[^.\d\n]{0,24}?(?<![\w.])(\d+)", re.I)
# Talk about the prospect's own score, with or without a number (an estimate in words is still an estimate).
SCORE_TALK = re.compile(r"\b(?:your|its|their|site'?s|website'?s)\s+(?:aeorank\s+|aeo\s+)?(?:score|grade|rating)\b|\bscored\b", re.I)
SCAN_BODY_CAP = 2_000_000
# aeorank-cli before 0.1.2 always scores Sitemap Presence 0 (aeorank bug #33), so its results are not
# quoted at all: a draft could otherwise tell a prospect a check fails when it does not.
SCAN_MIN_CLI = "0.1.2"
KNOWN_BUG = "cli_version_has_known_scoring_bug"


def version_tuple(v):
    """'0.1.2' -> (0, 1, 2, 1); a pre-release ('0.1.2-rc.1') sorts below its release; junk -> None."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?", (v or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if m.group(4) else 1) if m else None


def cli_too_old(version, minimum=SCAN_MIN_CLI):
    have, need = version_tuple(version), version_tuple(minimum)
    return have is None or need is None or have < need
SCAN_MAX_REDIRECTS = 5
FIELDS = ["id", "name", "website", "contact_email", "contact_url", "source_url", "segment", "country",
          "status", "first_sent_at", "followup_sent_at", "replied_at", "meeting_asked", "suppressed_at",
          "suppressed_why", "created_at"]


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else ""


def day_of(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def domain(url):
    h = urllib.parse.urlsplit(url).hostname or ""
    return h[4:] if h.startswith("www.") else h


def money(cents, cur="usd"):
    return ("$%.2f" % (cents / 100.0)) if cur.lower() == "usd" else "%.2f %s" % (cents / 100.0, cur.upper())


def email_sha(e):
    """sha256 of the email exactly as it will be sent (what an approval is bound to)."""
    canon = {k: e.get(k) for k in ("from", "to", "reply_to", "subject", "text", "headers")}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def emails_on_page(page):
    """Every address written on a page, whole (so a guessed part of a longer address never matches)."""
    t = html.unescape(urllib.parse.unquote(page or "")).lower()
    return {m.group(0).rstrip(".") for m in EMAIL.finditer(t)}


def source_problem(src, email):
    """A source URL must be a plain page: no query or fragment (a search page echoes what it is asked),
    and the address must not be in the URL itself (a not-found page may echo its path)."""
    u = urllib.parse.urlsplit(src)
    if u.query or u.fragment:
        return "source_url must be the listing page itself, without a query or fragment"
    if email and email.split("@")[0] + "@" in urllib.parse.unquote(src).lower():
        return "the contact email is in the source URL; it must be written on the page"
    return None


def redact(text):
    """Contact details out of support text before a model sees it."""
    return PHONE.sub("[phone]", EMAIL.sub("[email]", text or ""))


# ------------------------------------------------------------------ store
class Store:
    def __init__(self, root, product, clock):
        self.dir = os.path.join(root, product)
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.dir, "state.json")
        self.clock = clock
        blank = {"prospects": {}, "items": {}, "customers": {}, "tickets": {}, "suppressed": {}, "webhook_ids": {},
                 "usage": [], "spend_days": {}, "runs_days": {}, "records": []}
        self.s = json.load(open(self.path)) if os.path.exists(self.path) else blank
        for k, v in blank.items():
            self.s.setdefault(k, v)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def event(self, what, **kw):
        kw.update(event=what, at=iso(self.clock.now()))
        with open(os.path.join(self.dir, "events.jsonl"), "a") as f:
            f.write(json.dumps(kw, sort_keys=True) + "\n")


class Clock:
    """Real time, plus an offset the test harness may move (only with --test-clock)."""

    def __init__(self, root, test=False):
        self.test = test
        self.path = os.path.join(root, "clock.json")
        self.offset = json.load(open(self.path))["offset"] if test and os.path.exists(self.path) else 0

    def now(self):
        return time.time() + self.offset

    def advance(self, days):
        if not self.test:
            raise ValueError("the clock moves only with --test-clock")
        self.offset += int(days * DAY)
        with open(self.path, "w") as f:
            json.dump({"offset": self.offset}, f)


# ------------------------------------------------------------------ signatures
def sign_link(secret, *parts):
    msg = "|".join(parts).encode()
    return base64.urlsafe_b64encode(hmac.new(secret.encode(), msg, hashlib.sha256).digest()[:16]).decode().rstrip("=")


def verify_standard(secret, headers, body, prefix):
    """Svix / Standard Webhooks: {prefix}-id, -timestamp, -signature ("v1,<b64>" ...)."""
    wid, ts, sig = headers.get(prefix + "-id"), headers.get(prefix + "-timestamp"), headers.get(prefix + "-signature")
    if not (wid and ts and sig and secret):
        return None, "missing signature headers"
    try:
        if abs(time.time() - int(ts)) > WEBHOOK_WINDOW_S:
            return None, "stale timestamp"
    except ValueError:
        return None, "bad timestamp"
    try:
        key = base64.b64decode(secret.split("_", 1)[1] if secret.startswith("whsec_") else secret)
    except ValueError:
        return None, "bad secret"
    want = base64.b64encode(hmac.new(key, ("%s.%s." % (wid, ts)).encode() + body, hashlib.sha256).digest()).decode()
    for part in sig.split():
        v, _, s = part.partition(",")
        if v == "v1" and hmac.compare_digest(s, want):
            return wid, None
    return None, "bad signature"


def verify_stripe(secret, header, body):
    """Stripe-Signature: t=<unix>,v1=<hex hmac-sha256 of "t.body">."""
    if not (secret and header):
        return False, "missing signature"
    parts = {}
    for kv in header.split(","):
        k, _, v = kv.partition("=")
        parts.setdefault(k.strip(), []).append(v.strip())
    try:
        t = int(parts.get("t", ["0"])[0])
    except ValueError:
        return False, "bad timestamp"
    if abs(time.time() - t) > WEBHOOK_WINDOW_S:
        return False, "stale timestamp"
    want = hmac.new(secret.encode(), b"%d." % t + body, hashlib.sha256).hexdigest()
    if any(hmac.compare_digest(want, s) for s in parts.get("v1", [])):
        return True, None
    return False, "bad signature"


# ------------------------------------------------------------------ one product
class Product:
    def __init__(self, pid, conf, desk):
        self.id, self.c, self.desk = pid, conf, desk
        self.st = Store(desk.data, pid, desk.clock)
        self.env_prefix = "FLEET_%s_" % re.sub(r"[^A-Z0-9]", "_", pid.upper())

    # --- helpers
    @property
    def s(self):
        return self.st.s

    def now(self):
        return self.desk.clock.now()

    def secret(self, name):
        return self.desk.env.get(self.env_prefix + name, "")

    def name(self):
        return self.c["name"]

    def postal(self):
        return self.c["sender"]["postal_address"]

    def postal_missing(self):
        p = self.postal() or ""
        return (not p.strip()) or PLACEHOLDER_POSTAL in p

    def facts(self):
        return self.c.get("measured_facts", [])

    def allowed_numbers(self, extra=()):
        out = set()
        for f in self.facts():
            out.update(NUM.findall(f["value"]))
        for x in extra:
            out.update(NUM.findall(str(x)))
        return out

    def banned(self):
        return [b.lower() for b in self.desk.c.get("banned_phrases", []) + self.c.get("banned_phrases", [])]

    def lint(self, subject, body, kind, extra_numbers=()):
        p = []
        text = (subject + "\n" + body).lower()
        for b in self.banned():
            if b in text:
                p.append("contains a banned phrase: %r" % b)
        allowed = self.allowed_numbers(extra_numbers)
        for n in NUM.findall(subject + " " + body):
            if n not in allowed:
                p.append("number %s is not a measured fact or one of this customer's figures" % n)
        limits = self.desk.c.get("word_limits", {})
        words = len(body.split())
        if words > int(limits.get(kind, 160)):
            p.append("body too long (%d words, limit %s)" % (words, limits.get(kind, 160)))
        if kind != "post" and len(subject) > 90:
            p.append("subject longer than 90 characters")
        if "unsubscribe" in body.lower():
            p.append("leave the unsubscribe line out: the desk adds the footer")
        if EMAIL.search(body) and kind != "support":
            p.append("no email addresses in the body: the desk adds every address")
        return p

    # --- prospect scan (AEOrank): the desk measures, a model may only quote what was measured
    def scan_conf(self):
        return self.c.get("prospect_scan")

    def scan_facts(self, p):
        sc = (p or {}).get("scan") or {}
        return sc.get("facts", []) if sc.get("status") == "ok" else []

    def score_problems(self, p, subject, body):
        """A score claim must be the recorded score, and with no successful scan there is none to claim."""
        if not self.scan_conf():
            return []
        text = subject + "\n" + body
        claims = [a or b for a, b in SCORE_CLAIM.findall(text)]
        sc = (p or {}).get("scan") or {}
        if sc.get("status") != "ok":
            if claims or SCORE_TALK.search(text):
                return ["no AEOrank scan of this prospect succeeded: leave the score out (never estimate one)"]
            return []
        return ["score %s is not this prospect's measured AEOrank score (%d/100)" % (n, sc["score"])
                for n in claims if int(n) != int(sc["score"])]

    def _next_new(self):
        for p in self._ordered("prospects"):
            if p["status"] == "new" and not self.desk.outreach_suppressed(p["contact_email"]):
                return p
        return None

    def scan_job(self):
        """The prospect next_write hands out next, if it still needs its scan (marked so only one scan runs)."""
        conf = self.scan_conf()
        p = self._next_new() if conf else None
        if not p:
            return None
        sc = p.get("scan") or {}
        stale = sc.get("status") == "running" and self.now() - sc.get("started", 0) > 2 * int(conf.get("timeout_s", 240))
        if sc and not stale:
            return None
        p["scan"] = {"status": "running", "started": self.now()}
        return dict(p)

    def record_scan(self, pid, rec):
        self.s["prospects"][pid]["scan"] = rec
        self.st.event("prospect_scanned", id=pid, status=rec["status"], score=rec.get("score"),
                      tool_version=rec.get("tool_version"), error=rec.get("error"))

    def prepare_write(self, lock):
        """Before the outreach agent gets a prospect: scan its site (outside the lock; a scan takes minutes)."""
        with lock:
            job = self.scan_job()
            self.st.save()
        if not job:
            return
        try:
            rec = self.desk.run_prospect_scan(self, job)
        except Exception as e:                      # never leave a prospect "running", never guess a score
            rec = {"status": "failed", "tool": "aeorank-cli", "error": "scan error: %s" % str(e)[:200], "scanned_at": iso(self.now())}
        with lock:
            self.record_scan(job["id"], rec)
            self.st.save()

    def suppressed(self, email):
        return (email or "").lower() in self.s["suppressed"]

    def sent_today(self, kinds):
        today = day_of(self.now())
        return sum(1 for i in self.s["items"].values() if i["kind"] in kinds and i.get("sent_at") and day_of(i["sent_at"]) == today)

    def link(self, kind, ref):
        tok = "%s.%s" % (ref, sign_link(self.desk.link_secret, self.id, kind, ref))
        return "%s/u/%s/%s" % (self.desk.public_url, self.id, tok)

    def link_ref(self, kind, tok):
        ref, _, mac = tok.rpartition(".")
        return ref if ref and hmac.compare_digest(sign_link(self.desk.link_secret, self.id, kind, ref), mac) else None

    def review_link(self, item):
        exp = str(int(self.now() + REVIEW_LINK_DAYS * DAY))
        mac = sign_link(self.desk.link_secret, "review", self.id, item["id"], item["sha256"], exp)
        return "%s/r/%s/%s.%s.%s" % (self.desk.public_url, self.id, item["id"], exp, mac)

    def review_check(self, tok):
        try:
            iid, exp, mac = tok.split(".")
        except ValueError:
            return None, "bad link"
        it = self.s["items"].get(iid)
        if not it:
            return None, "unknown item"
        if not hmac.compare_digest(sign_link(self.desk.link_secret, "review", self.id, iid, it["sha256"], exp), mac):
            return None, "this link does not match the email as it is now"
        if int(exp) < self.now():
            return None, "link expired; use the newest digest"
        return it, None

    def _ordered(self, coll):
        return sorted(self.s[coll].values(), key=lambda x: x["created_at"])

    # --- the outbox
    def _new_item(self, kind, subject, text, to, ref, extra=None):
        snd = self.c["sender"]
        frm = snd["outreach_from"] if kind in OUTREACH else snd["customer_from"]
        reply = snd["outreach_reply_to"] if kind in OUTREACH else snd["customer_reply_to"]
        iid = "i_" + secrets.token_hex(5)
        email = None
        if kind != "post":
            heads = {}
            if kind in OUTREACH + ("onboarding", "report"):
                u = self.link("unsub", ref["unsub"])
                heads = {"List-Unsubscribe": "<%s>" % u + (", <mailto:%s>" % snd["unsubscribe_mailto"] if snd.get("unsubscribe_mailto") else ""),
                         "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
            email = {"from": frm, "to": [to], "reply_to": reply, "subject": subject, "text": text, "headers": heads}
        item = {"id": iid, "kind": kind, "status": "pending", "created_at": self.now(), "email": email,
                "sha256": email_sha(email) if email else hashlib.sha256(text.encode()).hexdigest(),
                "subject": subject, "text": text}
        item.update(ref.get("keys", {}))
        item.update(extra or {})
        # a new draft for the same target replaces an older one that is still waiting
        for old in self.s["items"].values():
            if old["status"] == "pending" and old["kind"] == kind and all(old.get(k) == v for k, v in ref.get("keys", {}).items()) \
                    and old.get("step") == item.get("step") and kind != "post":
                old.update(status="superseded", superseded_by=iid)
        self.s["items"][iid] = item
        self.st.event("drafted", item=iid, kind=kind, sha256=item["sha256"])
        return item

    def pending(self):
        return [i for i in self._ordered("items") if i["status"] == "pending"]

    def decide(self, iid, decision, sha, by):
        it = self.s["items"].get(iid)
        if not it:
            return 404, {"error": "unknown_item"}
        if decision not in ("approved", "rejected"):
            return 422, {"error": "decision must be approved or rejected"}
        if it["status"] != "pending":
            return 409, {"error": "not_pending", "status": it["status"]}
        if not sha or not hmac.compare_digest(sha, it["sha256"]):
            self.st.event("decision_refused", item=iid, why="sha256_mismatch")
            return 409, {"error": "sha256_mismatch", "detail": "approve the email exactly as shown; it is bound to its sha256"}
        it.update(status=decision, decided_at=self.now(), decided_by=by, decided_sha256=sha)
        if it["kind"] == "post" and decision == "approved":
            it["status"] = "approved_to_post"     # the desk never posts; Vin posts it himself
        self.st.event("decided", item=iid, kind=it["kind"], decision=decision, by=by, sha256=sha)
        return 200, {"item_id": iid, "status": it["status"]}

    def _blocked(self, it):
        """Why an approved email must not go now (None = it may go)."""
        e = it["email"]
        if email_sha(e) != it.get("decided_sha256"):
            return "changed_after_approval", True
        if self.postal_missing() and it["kind"] != "support":
            return "postal_address_not_set", False
        to = e["to"][0]
        if it["kind"] in OUTREACH and self.desk.outreach_suppressed(to):
            return "suppressed", True                 # one opt-out covers every product's outreach (same sender)
        if it["kind"] in ("onboarding", "report") and self.suppressed(to):
            return "suppressed", True
        if it["kind"] in OUTREACH:
            p = self.s["prospects"].get(it.get("prospect_id"), {})
            if p.get("suppressed_at"):
                return "suppressed", True
            if it["kind"] == "followup" and (p.get("replied_at") or p.get("followup_sent_at")):
                return "replied_or_already_followed_up", True
            if self.sent_today(OUTREACH) >= int(self.c["caps"]["outreach_per_day"]):
                return "outreach_cap", False
        elif self.sent_today(CUSTOMER + ("support",)) >= int(self.c["caps"]["customer_per_day"]):
            return "customer_cap", False
        if it["kind"] in CUSTOMER:
            c = self.s["customers"].get(it.get("customer_id"), {})
            if c.get("status") == "canceled" and it["kind"] != "renewal":
                return "customer_canceled", True
        return None, False

    def next_send(self):
        why_wait = []
        for it in self._ordered("items"):
            if it["status"] != "approved":
                continue
            why, final = self._blocked(it)
            if why and final:
                it.update(status="dropped", dropped_why=why)
                self.st.event("dropped", item=it["id"], why=why)
                continue
            if why:
                why_wait.append(why)
                continue
            return 200, {"item_id": it["id"], "kind": it["kind"], "subject": it["subject"]}
        waiting = len(self.pending())
        return 200, {"done": True, "reason": (", ".join(sorted(set(why_wait))) + " (approved emails wait)") if why_wait
                     else "nothing approved to send", "waiting_for_approval": waiting}

    def dispatch(self, a):
        it = self.s["items"].get(a.get("item_id", ""))
        if not it or it["kind"] == "post":
            return 404, {"error": "unknown_item"}
        if it["status"] == "sent":
            return 200, {"sent": True, "already": True, "resend_id": it["resend_id"]}
        if it["status"] != "approved":
            self.st.event("dispatch_refused", item=it["id"], why="not_approved", status=it["status"])
            return 409, {"error": "not_approved", "status": it["status"], "detail": "only emails a person approved are sent"}
        why, final = self._blocked(it)
        if why:
            if final:
                it.update(status="dropped", dropped_why=why)
            self.st.event("dispatch_refused", item=it["id"], why=why)
            return 409, {"error": why}
        res = self.desk.resend(it["email"], "fleet-%s-%s" % (self.id, it["id"]),
                               tags=[{"name": "product", "value": self.id}, {"name": "kind", "value": it["kind"]},
                                     {"name": "item", "value": it["id"]}])
        if not res.get("sent"):
            self.st.event("dispatch_failed", item=it["id"], why=res.get("why"))
            return 502, {"error": "resend_failed", "detail": res.get("why")}
        it.update(status="sent", sent_at=self.now(), resend_id=res["id"])
        self._after_sent(it)
        self.st.event("sent", item=it["id"], kind=it["kind"], resend_id=res["id"], sha256=it["sha256"])
        return 200, {"sent": True, "item_id": it["id"], "resend_id": res["id"], "kind": it["kind"]}

    def _after_sent(self, it):
        t = it["sent_at"]
        if it["kind"] in OUTREACH:
            p = self.s["prospects"][it["prospect_id"]]
            if it["kind"] == "first":
                p.update(status="sent", first_sent_at=t, first_resend_id=it["resend_id"])
            else:
                p.update(status="followed_up", followup_sent_at=t)
        elif it["kind"] == "onboarding":
            self.s["customers"][it["customer_id"]].setdefault("onboarding", {})[it["step"]] = t
        elif it["kind"] == "report":
            self.s["customers"][it["customer_id"]]["last_report_at"] = t
        elif it["kind"] == "renewal":
            self.s["customers"][it["customer_id"]]["renewal_reminded_for"] = it["renewal_at"]
        elif it["kind"] == "support":
            self.s["tickets"][it["ticket_id"]].update(status="answered", answered_at=t)

    # --- prospecting
    def add_prospect(self, a):
        miss = [k for k in ("name", "website", "source_url", "segment") if not a.get(k)]
        if miss:
            return 422, {"error": "missing", "fields": miss}
        src = a["source_url"]
        u = urllib.parse.urlsplit(src)
        if u.scheme != "https" or (u.hostname or "") not in set(self.c["prospecting"]["source_hosts"]):
            return 422, {"error": "source_not_allowed", "detail": "source_url must be https on an allowed public source"}
        if a["segment"] not in self.c["prospecting"]["segments"]:
            return 422, {"error": "segment_not_allowed", "allowed": self.c["prospecting"]["segments"]}
        if (a.get("country") or "").upper() in set(self.c["prospecting"].get("skip_countries", [])):
            return 422, {"error": "country_skipped", "detail": "consent rules for this country are not checked yet"}
        today = day_of(self.now())
        if sum(1 for p in self.s["prospects"].values() if day_of(p["created_at"]) == today) >= int(self.c["prospecting"]["per_day"]):
            return 429, {"error": "daily_prospect_limit"}
        dom = domain(a["website"])
        email = (a.get("contact_email") or "").strip().lower()
        if email and not EMAIL.fullmatch(email):
            return 422, {"error": "bad_email", "detail": "one address, exactly as written on the source page"}
        why = source_problem(src, email)
        if why:
            self.st.event("prospect_refused", why="source_url_shape", source_url=src)
            return 422, {"error": "source_not_allowed", "detail": why}
        for p in self.s["prospects"].values():
            if p["domain"] == dom or (email and p.get("contact_email") == email):
                return 200, {"saved": False, "duplicate": p["id"]}
        if email:
            try:
                page = self.desk.fetch_source(src).lower()
            except (urllib.error.URLError, OSError) as e:
                return 422, {"error": "source_unreadable", "detail": str(e)[:200]}
            if email not in emails_on_page(page):
                self.st.event("prospect_refused", why="email_not_on_source", source_url=src)
                return 422, {"error": "email_not_on_source", "detail": "the contact email must appear on the source page; never guess an address"}
            if self.desk.outreach_suppressed(email):
                return 200, {"saved": False, "suppressed": True}
        pid = "p_" + secrets.token_hex(4)
        self.s["prospects"][pid] = {
            "id": pid, "name": a["name"][:120], "website": a["website"], "domain": dom, "contact_email": email,
            "contact_url": a.get("contact_url", ""), "source_url": src, "segment": a["segment"],
            "country": a.get("country", ""), "status": "new" if email else "contact_form_only", "created_at": self.now()}
        self.st.event("prospect_added", id=pid, source_url=src)
        return 201, {"saved": True, "prospect_id": pid}

    def next_write(self):
        p = self._next_new()
        if not p:
            return 200, {"done": True}
        slug = urllib.parse.urlsplit(p["source_url"]).path.rstrip("/").rsplit("/", 1)[-1]
        d = {"prospect_id": p["id"], "company": p["name"], "slug": slug, "segment": p["segment"],
             "story": self.c["story"], "facts": [f["text"] for f in self.facts()],
             "fact": self.facts()[0]["text"] if self.facts() else ""}
        if self.scan_conf():
            pf = self.scan_facts(p)
            d["prospect_facts"] = [f["text"] for f in pf]
            d["score_line"] = ("allowed: quote the score fact word for word, never another number" if pf else
                               "none: no AEOrank scan of this site succeeded, so say nothing about its score")
        return 200, d

    def followup_due(self, p):
        return (p["status"] == "sent" and p.get("first_sent_at") and not p.get("replied_at") and not p.get("suppressed_at")
                and not p.get("followup_sent_at") and not self.desk.outreach_suppressed(p["contact_email"])
                and self.now() - p["first_sent_at"] >= int(self.c["outreach"]["followup_after_days"]) * DAY
                and not any(i["kind"] == "followup" and i.get("prospect_id") == p["id"] and i["status"] in ("pending", "approved", "sent")
                            for i in self.s["items"].values()))

    def next_followup(self):
        for p in self._ordered("prospects"):
            if self.followup_due(p):
                return 200, {"prospect_id": p["id"], "company": p["name"],
                             "days_since": int((self.now() - p["first_sent_at"]) // DAY)}
        return 200, {"done": True, "reason": "no follow-up due"}

    # --- customers
    def cust_ref(self, c):
        first = (c.get("name") or "").split(" ")[0] if self.c.get("share_first_name") else ""
        return {"customer_ref": c["id"], "plan": c.get("plan", ""), "interval": c.get("interval", ""),
                "first_name": first, "greeting": ("Hi " + first) if first else "Hi"}

    def onboarding_due(self, c):
        if c.get("status") != "active" or self.suppressed(c.get("email")):
            return None
        done = c.get("onboarding", {})
        for st in self.c["onboarding"]["steps"]:
            if st["key"] in done:
                continue
            if any(i["kind"] == "onboarding" and i.get("customer_id") == c["id"] and i.get("step") == st["key"]
                   and i["status"] in ("pending", "approved") for i in self.s["items"].values()):
                return None                      # this step waits for approval or sending
            if self.now() - c["created_at"] >= st["day"] * DAY:
                return st
            return None
        return None

    def next_onboarding(self):
        for c in self._ordered("customers"):
            st = self.onboarding_due(c)
            if st:
                d = self.cust_ref(c)
                d.update(step=st["key"], brief=st["brief"], product=self.name(), facts=[f["text"] for f in self.facts()],
                         help_url=self.c.get("help_url", ""))
                return 200, d
        return 200, {"done": True}

    def report_due(self, c):
        if c.get("status") != "active":
            return None
        busy = any(i["kind"] in ("report", "renewal") and i.get("customer_id") == c["id"] and i["status"] in ("pending", "approved")
                   for i in self.s["items"].values())
        if busy:
            return None
        rn = self.c.get("renewals", {})
        days = int(rn.get("notice_days", {}).get(c.get("interval", ""), 0))
        if days and c.get("renewal_at") and c.get("renewal_reminded_for") != c["renewal_at"] \
                and 0 < c["renewal_at"] - self.now() <= days * DAY and not c.get("cancel_at_period_end"):
            return "renewal"
        if self.suppressed(c.get("email")):
            return None                          # renewal notices still go; optional reports do not
        every = int(self.c["reports"]["every_days"])
        last = c.get("last_report_at") or c["created_at"]
        if self.now() - last >= every * DAY and c.get("facts"):
            return "report"
        return None

    def next_report(self):
        for c in self._ordered("customers"):
            kind = self.report_due(c)
            if not kind:
                continue
            d = self.cust_ref(c)
            d.update(kind=kind, product=self.name())
            if kind == "renewal":
                date = day_of(c["renewal_at"])
                price = money(c.get("price_cents", 0), c.get("currency", "usd"))
                d.update(facts_line="Your %s plan renews on %s at %s." % (c.get("plan", ""), date, price),
                         renews_on=date, price=price, manage_url=self.c["renewals"].get("manage_url", ""))
            else:
                f = c.get("facts", {})
                labels = self.c["reports"]["labels"]
                parts = ["%s %s" % (f[k], labels.get(k, k.replace("_", " "))) for k in labels if k in f]
                d.update(facts_line="; ".join(parts), period=c.get("facts_period", ""))
            return 200, d
        return 200, {"done": True}

    def customer_numbers(self, c, kind):
        out = []
        if kind == "report":
            out += [str(v) for v in (c.get("facts") or {}).values()] + [c.get("facts_period", "")]
        if kind == "renewal":
            out += [day_of(c["renewal_at"]), money(c.get("price_cents", 0), c.get("currency", "usd"))]
        return out

    # --- drafts (all kinds that become an email)
    def save_draft(self, a):
        kind = a.get("kind", "")
        if kind not in OUTREACH + CUSTOMER:
            return 422, {"error": "kind must be one of %s" % ", ".join(OUTREACH + CUSTOMER)}
        if self.postal_missing():
            return 503, {"error": "postal_address_not_set", "detail": "CAN-SPAM: set the postal address before drafting (it is still %s)" % PLACEHOLDER_POSTAL}
        subject, body = (a.get("subject") or "").strip(), (a.get("body") or "").strip()
        if not subject or not body:
            return 422, {"error": "subject and body are required"}
        snd = self.c["sender"]
        if kind in OUTREACH:
            p = self.s["prospects"].get(a.get("prospect_id", ""))
            if not p:
                return 404, {"error": "unknown_prospect"}
            problems = self.lint(subject, body, kind, [f["value"] for f in self.scan_facts(p)])
            problems += self.score_problems(p, subject, body)
            if problems:
                self.st.event("draft_refused", kind=kind, problems=problems)
                return 422, {"error": "draft_refused", "problems": problems}
            if kind == "first" and p["status"] != "new":
                return 409, {"error": "not_ready", "status": p["status"]}
            if kind == "followup" and not self.followup_due(p):
                return 409, {"error": "followup_not_due"}
            if kind == "followup" and p.get("first_subject"):
                subject = "Re: " + p["first_subject"]
            footer = ("\n\n--\n%s\n%s\nYou are getting this because %s is listed at %s. "
                      "To stop all email from us, reply \"unsubscribe\" or open %s" %
                      (snd["outreach_name"], self.postal(), p["name"], p["source_url"], self.link("unsub", "p." + p["id"])))
            it = self._new_item(kind, subject, body + footer, p["contact_email"],
                                {"unsub": "p." + p["id"], "keys": {"prospect_id": p["id"]}})
            if kind == "first":
                p.update(status="drafted", first_subject=subject)
            return 201, {"saved": True, "item_id": it["id"], "status": "waiting for approval"}
        c = self.s["customers"].get(a.get("customer_ref", ""))
        if not c:
            return 404, {"error": "unknown_customer"}
        extra = {}
        if kind == "onboarding":
            st = self.onboarding_due(c)
            if not st or st["key"] != a.get("step"):
                return 409, {"error": "onboarding_step_not_due"}
            extra["step"] = st["key"]
        else:
            due = self.report_due(c)
            if due != kind:
                return 409, {"error": "%s_not_due" % kind}
            if kind == "renewal":
                extra["renewal_at"] = c["renewal_at"]
        problems = self.lint(subject, body, kind, self.customer_numbers(c, kind))
        if problems:
            self.st.event("draft_refused", kind=kind, problems=problems)
            return 422, {"error": "draft_refused", "problems": problems}
        if kind == "renewal":
            footer = ("\n\n--\n%s\n%s\nThis notice is about your subscription. Manage or cancel it: %s" %
                      (self.name(), self.postal(), self.c["renewals"].get("manage_url", "")))
        else:
            footer = ("\n\n--\n%s\n%s\nYou get this because you have a %s account. To stop these emails, open %s" %
                      (self.name(), self.postal(), self.name(), self.link("unsub", "c." + c["id"])))
        it = self._new_item(kind, subject, body + footer, c["email"], {"unsub": "c." + c["id"], "keys": {"customer_id": c["id"]}}, extra)
        return 201, {"saved": True, "item_id": it["id"], "status": "waiting for approval"}

    # --- marketing (drafts only; the desk never posts)
    def next_marketing(self):
        m = self.c["marketing"]
        today = day_of(self.now())
        made = [i for i in self.s["items"].values() if i["kind"] == "post" and day_of(i["created_at"]) == today]
        if len(made) >= int(m["posts_per_day"]):
            return 200, {"done": True, "reason": "today's posts are drafted"}
        n = sum(1 for i in self.s["items"].values() if i["kind"] == "post")
        topic = m["topics"][n % len(m["topics"])]
        channel = m["channels"][n % len(m["channels"])]
        return 200, {"channel": channel, "topic": topic, "story": self.c["story"], "product": self.name(),
                     "url": self.c.get("site_url", ""), "facts": [f["text"] for f in self.facts()],
                     "rules": "plain words, no numbers unless a fact as given, no competitor names"}

    def save_post(self, a):
        channel, text = a.get("channel", ""), (a.get("text") or "").strip()
        if channel not in self.c["marketing"]["channels"]:
            return 422, {"error": "unknown channel", "allowed": self.c["marketing"]["channels"]}
        if not text:
            return 422, {"error": "text required"}
        problems = self.lint(a.get("title", ""), text, "post")
        if problems:
            self.st.event("draft_refused", kind="post", problems=problems)
            return 422, {"error": "draft_refused", "problems": problems}
        it = self._new_item("post", a.get("title", "")[:120], text, None, {"keys": {}}, {"channel": channel})
        return 201, {"saved": True, "item_id": it["id"], "status": "waiting for approval (Vin posts approved drafts himself)"}

    # --- support
    def sensitive(self, text):
        t = text.lower()
        return sorted({w for w in self.desk.c.get("sensitive_words", []) + self.c.get("support", {}).get("sensitive_words", []) if w in t})

    def add_ticket(self, sender, subject, text, source):
        m = EMAIL.search(sender or "")
        addr = m.group(0).lower() if m else ""
        cust = next((c for c in self.s["customers"].values() if c.get("email") == addr), None)
        tid = "t_" + secrets.token_hex(4)
        why = self.sensitive(subject + "\n" + text)
        t = {"id": tid, "from": addr, "customer_id": cust["id"] if cust else "", "subject": subject[:200],
             "text_redacted": redact(text)[:4000], "created_at": self.now(), "source": source,
             "status": "escalated" if why else "open", "escalated_by": "desk" if why else "", "escalation_reasons": why}
        self.s["tickets"][tid] = t
        self.st.event("ticket", id=tid, escalated=bool(why), reasons=why)
        if why:
            self.desk.alert(self, "Support ticket needs you (%s): %s" % (", ".join(why), redact(subject)[:80]), t)
        return t

    def next_ticket(self):
        for t in self._ordered("tickets"):
            if t["status"] == "open":
                return 200, {"ticket_id": t["id"], "subject": redact(t["subject"]), "text": t["text_redacted"],
                             "is_customer": bool(t["customer_id"]), "product": self.name(),
                             "help_facts": self.c.get("support", {}).get("help_facts", []),
                             "help_text": " ".join(self.c.get("support", {}).get("help_facts", []))}
        return 200, {"done": True}

    def escalate(self, a):
        t = self.s["tickets"].get(a.get("ticket_id", ""))
        if not t:
            return 404, {"error": "unknown_ticket"}
        if t["status"] not in ("open", "escalated"):
            return 409, {"error": "ticket_closed", "status": t["status"]}
        t.update(status="escalated", escalated_by=t.get("escalated_by") or "agent", escalation_reasons=t.get("escalation_reasons") or [],
                 escalation_note=(a.get("reason") or "")[:300])
        self.st.event("escalated", id=t["id"], by="agent")
        self.desk.alert(self, "Support ticket needs you: %s" % redact(t["subject"])[:80], t)
        return 200, {"escalated": True, "ticket_id": t["id"]}

    def save_reply(self, a):
        t = self.s["tickets"].get(a.get("ticket_id", ""))
        if not t:
            return 404, {"error": "unknown_ticket"}
        if t["status"] == "escalated":
            return 409, {"error": "must_escalate", "detail": "a person answers this ticket"}
        if t["status"] != "open":
            return 409, {"error": "ticket_closed", "status": t["status"]}
        body = (a.get("body") or "").strip()
        why = self.sensitive(body)
        if why:
            return 409, {"error": "must_escalate", "detail": "the reply touches %s; escalate instead" % ", ".join(why)}
        problems = self.lint("Re: " + t["subject"], body, "support",
                             [t["subject"]] + self.c.get("support", {}).get("help_facts", []))
        if problems:
            return 422, {"error": "draft_refused", "problems": problems}
        if not t["from"]:
            return 409, {"error": "no_reply_address"}
        text = body + "\n\n--\n%s support" % self.name()
        it = self._new_item("support", "Re: " + t["subject"], text, t["from"], {"keys": {"ticket_id": t["id"]}})
        t["status"] = "drafted"
        return 201, {"saved": True, "item_id": it["id"], "ticket_id": t["id"], "status": "waiting for approval"}

    # --- webhooks
    def resend_event(self, ev):
        t, d = ev.get("type", ""), ev.get("data") or {}
        if t in ("email.bounced", "email.complained"):
            for addr in d.get("to") or []:
                self.suppress(addr, t)
            return {"handled": t}
        if t != "email.received":
            return {"handled": "ignored" if t != "email.delivered" else t}
        m = EMAIL.search(d.get("from") or "")
        addr = m.group(0).lower() if m else ""
        to = " ".join(d.get("to") or []).lower()
        subject, text = d.get("subject") or "", d.get("text") or ""
        support_addrs = [x.lower() for x in self.c.get("support", {}).get("addresses", [])]
        unsub_addrs = {(q.c["sender"].get("unsubscribe_mailto") or "").lower() for q in self.desk.products.values()} - {""}
        if addr and any(u in to for u in unsub_addrs):
            # List-Unsubscribe mailto: any mail to this address is an opt-out, whatever it says
            for q in self.desk.products.values():
                q.suppress(addr, "mailto_unsubscribe")
            return {"handled": "unsubscribe"}
        if not any(s in to for s in support_addrs):
            # Resend webhooks are account-wide, so every product's hook sees every inbound email. Outreach
            # replies go to one shared address: match the prospect in whichever product wrote to them.
            # Anything else not sent to this product's support address is not this product's business.
            for q in [self] + [x for x in self.desk.products.values() if x is not self]:
                for p in q.s["prospects"].values():
                    if p["contact_email"] and p["contact_email"] == addr:
                        p["replied_at"] = p.get("replied_at") or q.now()
                        low = (subject + "\n" + text).lower()
                        if any(w in low for w in self.desk.c.get("unsubscribe_words", [])):
                            for x in self.desk.products.values():
                                x.suppress(addr, "reply_unsubscribe", ("p." + p["id"]) if x is q else None)
                            return {"handled": "unsubscribe", "product": q.id, "prospect_id": p["id"]}
                        p["meeting_asked"] = p.get("meeting_asked") or any(w in low for w in self.desk.c.get("meeting_words", []))
                        p["status"] = "replied"
                        q.st.event("replied", id=p["id"], meeting_asked=p["meeting_asked"])
                        return {"handled": "reply", "product": q.id, "prospect_id": p["id"], "meeting_asked": p["meeting_asked"]}
            return {"handled": "ignored", "why": "not addressed to this product's support address"}
        tk = self.add_ticket(d.get("from") or "", subject, text, "email")
        return {"handled": "ticket", "ticket_id": tk["id"], "escalated": tk["status"] == "escalated"}

    def suppress(self, email, why, ref=None):
        email = (email or "").lower()
        if email:
            self.s["suppressed"][email] = {"at": self.now(), "why": why}
        if ref and ref.startswith("p."):
            p = self.s["prospects"].get(ref[2:])
            if p:
                p.update(suppressed_at=self.now(), suppressed_why=why, status="suppressed")
                if p["contact_email"]:
                    self.s["suppressed"][p["contact_email"]] = {"at": self.now(), "why": why}
        if ref and ref.startswith("c."):
            c = self.s["customers"].get(ref[2:])
            if c and c.get("email"):
                self.s["suppressed"][c["email"]] = {"at": self.now(), "why": why}
        for p in self.s["prospects"].values():
            if email and p["contact_email"] == email:
                p.update(suppressed_at=self.now(), suppressed_why=why, status="suppressed")
        self.st.event("suppressed", email_sha256=hashlib.sha256(email.encode()).hexdigest()[:16], why=why, ref=ref)

    def stripe_mine(self, typ, o):
        """True/False when the event names a Stripe product, price or payment link; None when it names none.
        Both products may share one Stripe account, whose webhooks then deliver every event to both."""
        sc = self.c.get("stripe") or {}
        ids = set(sc.get("product_ids", [])) | set(sc.get("price_ids", []))
        links = set(sc.get("payment_links", []))
        seen = []
        md = o.get("metadata") or {}
        if md.get("product"):
            seen.append(md["product"] == self.id)
        if o.get("payment_link"):
            seen.append(o["payment_link"] in links)
        rows = ((o.get("lines") or {}).get("data") or []) + ((o.get("items") or {}).get("data") or [])
        for ln in rows:
            pr = ln.get("price") or ln.get("plan") or {}
            for k in (pr.get("product"), pr.get("id")):
                if k:
                    seen.append(k in ids)
        return any(seen) if seen else None

    def stripe_event(self, ev):
        typ, o = ev.get("type", ""), (ev.get("data") or {}).get("object") or {}
        live = bool(ev.get("livemode"))
        cid = o.get("customer") or ""
        if not cid:
            return {"handled": "ignored", "why": "no customer"}
        c = next((x for x in self.s["customers"].values() if x["stripe_customer"] == cid), None)
        mine = self.stripe_mine(typ, o)
        if mine is False or (mine is None and typ in ("checkout.session.completed", "invoice.paid")):
            # never adopt another product's customer: no onboarding, reports or revenue from its events
            self.st.event("stripe_ignored", type=typ, why="not this product" if mine is False else "names no product of ours")
            return {"handled": "ignored", "why": "not this product's Stripe product, price or payment link"}

        def ensure(email, name):
            nonlocal c
            if not c:
                k = "c_" + secrets.token_hex(4)
                c = {"id": k, "stripe_customer": cid, "email": (email or "").lower(), "name": name or "", "status": "active",
                     "created_at": self.now(), "livemode": live, "revenue_cents": 0, "refunded_cents": 0, "currency": "usd",
                     "onboarding": {}, "plan": "", "interval": ""}
                self.s["customers"][k] = c
                self.st.event("customer_added", id=k, livemode=live)
            elif email and not c.get("email"):
                c["email"] = email.lower()
            return c

        if typ == "checkout.session.completed":
            det = o.get("customer_details") or {}
            ensure(det.get("email"), det.get("name"))
            md = o.get("metadata") or {}
            c.update(plan=md.get("plan", c.get("plan", "")), status="active")
            if o.get("mode") == "payment" and o.get("payment_status") == "paid":
                c["revenue_cents"] += int(o.get("amount_total") or 0)
                self._revenue(c, int(o.get("amount_total") or 0), live)
            return {"handled": typ, "customer_ref": c["id"]}
        if typ == "invoice.paid":
            ensure(o.get("customer_email"), o.get("customer_name"))
            amt = int(o.get("amount_paid") or 0)
            c["revenue_cents"] += amt
            c["currency"] = o.get("currency", "usd")
            lines = ((o.get("lines") or {}).get("data") or [{}])
            ln = lines[0] if lines else {}
            per = ln.get("period") or {}
            if per.get("end"):
                c["renewal_at"] = int(per["end"])
            price = ln.get("price") or ln.get("plan") or {}
            rec = price.get("recurring") or {}
            c["interval"] = {"year": "annual", "month": "monthly"}.get(rec.get("interval") or price.get("interval"), c.get("interval", ""))
            c["price_cents"] = int(price.get("unit_amount") or price.get("amount") or amt)
            c["plan"] = (price.get("nickname") or (price.get("metadata") or {}).get("plan") or c.get("plan") or "")
            c["status"] = "active"
            c["paid_invoices"] = c.get("paid_invoices", 0) + 1
            self._revenue(c, amt, live)
            return {"handled": typ, "customer_ref": c["id"]}
        if typ == "customer.subscription.updated" and c:
            if o.get("current_period_end"):
                c["renewal_at"] = int(o["current_period_end"])
            c["cancel_at_period_end"] = bool(o.get("cancel_at_period_end"))
            return {"handled": typ}
        if typ == "customer.subscription.deleted" and c:
            c.update(status="canceled", canceled_at=self.now())
            self.st.event("customer_canceled", id=c["id"])
            return {"handled": typ}
        if typ == "charge.refunded" and c:
            amt = int(o.get("amount_refunded") or 0)
            c["refunded_cents"] = amt
            self.st.event("refund", id=c["id"], cents=amt)
            return {"handled": typ}
        return {"handled": "ignored"}

    def _revenue(self, c, cents, live):
        self.st.event("revenue", id=c["id"], cents=cents, livemode=live)

    def usage_event(self, ev):
        ref = ev.get("customer") or ""
        c = self.s["customers"].get(ref) or next((x for x in self.s["customers"].values()
                                                  if ref and (x["stripe_customer"] == ref or x.get("email") == ref.lower())), None)
        if not c:
            return 404, {"error": "unknown_customer"}
        facts = {k: v for k, v in (ev.get("facts") or {}).items() if k in self.c["reports"]["labels"] and isinstance(v, (int, float))}
        c.update(facts=facts, facts_period=str(ev.get("period", ""))[:40], facts_at=self.now())
        self.st.event("usage", id=c["id"], keys=sorted(facts))
        return 200, {"recorded": True, "customer_ref": c["id"], "facts": sorted(facts)}

    # --- numbers
    def counts_customer(self, c):
        return c.get("paid_invoices", 0) + (1 if c.get("revenue_cents") else 0) > 0 and \
            (c.get("livemode") or self.desk.c.get("count_test_mode", False))

    def scoreboard(self, since):
        now = self.now()
        cs = [c for c in self.s["customers"].values() if self.counts_customer(c)]
        paying = [c for c in cs if c.get("status") == "active"]
        rev = sum(c.get("revenue_cents", 0) - c.get("refunded_cents", 0) for c in cs)
        items = list(self.s["items"].values())
        sent = [i for i in items if i.get("sent_at")]
        ps = list(self.s["prospects"].values())
        spend = sum(float(v) for v in self.s["spend_days"].values())
        runs = sum(v.get("completed", 0) for v in self.s["runs_days"].values())
        fixed = float(self.c.get("fixed_cost_usd_per_day", 0)) * max(1, len(self.s["spend_days"]))
        return {
            "product": self.name(),
            "paying_customers": len(paying), "customers_total": len(cs),
            "new_customers_24h": sum(1 for c in cs if c["created_at"] >= since),
            "revenue_usd": round(rev / 100.0, 2), "currency": "usd",
            "canceled": sum(1 for c in cs if c.get("status") == "canceled"),
            "runs": runs, "runs_failed": sum(v.get("failed", 0) for v in self.s["runs_days"].values()),
            "receipts": len([i for i in sent if i.get("resend_id")]),
            "receipts_detail": "emails sent with a provider receipt, each after its approval",
            "approvals": sum(1 for i in items if i.get("decided_at")),
            "model_spend_usd": round(spend, 6), "fixed_cost_usd": round(fixed, 2),
            "cost_per_customer_usd": round((spend + fixed) / len(paying), 4) if paying else None,
            "outreach": {"prospects": len(ps), "sent": sum(1 for i in sent if i["kind"] == "first"),
                         "followups": sum(1 for i in sent if i["kind"] == "followup"),
                         "replies": sum(1 for p in ps if p.get("replied_at")), "meetings_asked": sum(1 for p in ps if p.get("meeting_asked")),
                         "unsubscribed": sum(1 for p in ps if p.get("suppressed_at"))},
            "waiting_for_approval": {k: sum(1 for i in items if i["status"] == "pending" and i["kind"] == k) for k in KINDS},
            "approved_waiting_to_send": sum(1 for i in items if i["status"] == "approved"),
            "posts_ready_to_paste": [{"channel": i["channel"], "text": i["text"]} for i in items if i["status"] == "approved_to_post" and not i.get("posted_at")],
            "escalations_open": [{"ticket": t["id"], "subject": redact(t["subject"]), "by": t.get("escalated_by"),
                                  "reasons": t.get("escalation_reasons")} for t in self.s["tickets"].values() if t["status"] == "escalated"],
            "sent_24h": sum(1 for i in sent if i["sent_at"] >= since),
            "last_record": self.s["records"][-1] if self.s["records"] else None,
        }


# ------------------------------------------------------------------ the desk
class Desk:
    def __init__(self, data, conf_path, env, clock):
        self.data, self.env, self.clock = data, env, clock
        c = json.load(open(conf_path))
        base = os.path.dirname(os.path.abspath(conf_path))
        self.c = c
        self.public_url = c["public_url"].rstrip("/")
        self.link_secret = env["FLEET_DESK_LINK_SECRET"]
        self.products = {}
        for pid, path in c["products"].items():
            pc = json.load(open(path if os.path.isabs(path) else os.path.join(base, path)))
            for k, v in c.get("product_overrides", {}).get(pid, {}).items():   # one level deep
                if isinstance(v, dict) and isinstance(pc.get(k), dict):
                    pc[k] = dict(pc[k], **v)
                else:
                    pc[k] = v
            self.products[pid] = Product(pid, pc, self)
        self.dg = Store(data, "_scoreboard", clock)

    def outreach_suppressed(self, email):
        e = (email or "").lower()
        return bool(e) and any(e in p.s["suppressed"] for p in self.products.values())

    def fetch_source(self, url):
        for pre, local in self.c.get("source_rewrite", {}).items():   # test only
            if url.startswith(pre):
                url = local + url[len(pre):]
        host = urllib.parse.urlsplit(url).hostname

        class SameHost(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, hdrs, newurl):
                if urllib.parse.urlsplit(newurl).hostname != host:      # an open redirect must not lend a page
                    raise urllib.error.URLError("source redirects to another host")
                return super().redirect_request(req, fp, code, msg, hdrs, newurl)

        req = urllib.request.Request(url, headers={"User-Agent": "volent-fleet-desk/1 (source check)"})
        with urllib.request.build_opener(SameHost).open(req, timeout=20) as r:
            return r.read(2_000_000).decode("utf-8", "replace")

    # --- the prospect scan's egress gate. aeorank-cli runs with aeorank_gate.mjs, which hands every
    # fetch() to scan_gate_fetch and refuses every other connection. Rules, checked on each request
    # and each redirect hop: GET only, no request body, https on port 443, no user or password in the
    # URL, the host is the prospect's own (its website host as written on its public source page, or
    # that host's www/apex twin), and every address it resolves to is public. No cookies or
    # credentials are sent. A scan has a request budget and a time limit.
    def _rewrite(self, url):
        for pre, local in self.c.get("source_rewrite", {}).items():   # test only
            if url.startswith(pre):
                return local + url[len(pre):]
        return None

    def resolve(self, host):
        """Every address the host resolves to (tests replace this to play a resolver that changes its answer)."""
        return [i[4][0] for i in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)]

    def resolve_public(self, host):
        """Resolve once and validate: the address to connect to, or None. All answers must be public, and
        the caller connects to exactly the address returned here (no second lookup to rebind)."""
        try:
            ipaddress.ip_address(host.strip("[]"))
            return None                                                 # an IP literal is not a prospect's site
        except ValueError:
            pass
        try:
            addrs = [ipaddress.ip_address(a.split("%")[0]) for a in self.resolve(host)]
        except (OSError, ValueError):
            return None
        if not addrs or not all(a.is_global for a in addrs):
            return None
        return str(addrs[0])

    def public_host(self, host):
        return self.resolve_public(host) is not None

    def scan_url_problem(self, url, hosts):
        return self._scan_check(url, hosts)[0]

    def _scan_check(self, url, hosts):
        """(problem, ip): ip is the validated address the fetch must connect to (None in test rewrites)."""
        why = self._scan_static(url, hosts)
        if why:
            return why, None
        if self._rewrite(url) is not None:
            return None, None
        host = urllib.parse.urlsplit(url).hostname.lower().rstrip(".")
        ip = self.resolve_public(host)
        if ip is None:
            return "host %s does not resolve to public addresses only" % host, None
        return None, ip

    def _scan_static(self, url, hosts):
        try:
            u = urllib.parse.urlsplit(url)
            port = u.port
        except ValueError:
            return "bad URL"
        host = (u.hostname or "").lower().rstrip(".")
        if u.scheme != "https":
            return "not https"
        if u.username or u.password:
            return "credentials in the URL"
        if port not in (None, 443):
            return "port %s is not allowed" % port
        if host not in hosts:
            return "host %s is not the prospect's own site" % host
        return None

    def scan_target(self, p):
        """The URL to scan and the hosts the scan may reach. The website must be https, and its host
        must be written on the prospect's public source page (so a model cannot point the scan elsewhere)."""
        u = urllib.parse.urlsplit(p.get("website") or "")
        host = (u.hostname or "").lower().rstrip(".")
        if u.scheme != "https" or not host:
            raise ValueError("the prospect's website is not an https URL")
        twin = host[4:] if host.startswith("www.") else "www." + host
        page = html.unescape(urllib.parse.unquote(self.fetch_source(p["source_url"]))).lower()
        on_page = set(re.findall(r"https?://([a-z0-9.-]+)", page))
        if host not in on_page and twin not in on_page:
            raise ValueError("the website's host is not written on the prospect's source page")
        return "https://%s/" % host, {host, twin}

    def _scan_get(self, url, ua, ip=None):
        ua = re.sub(r"[^\x20-\x7e]", "", ua)[:120] or "volent-fleet-desk/1 (aeorank scan)"
        if ip is not None:
            return self._pinned_get(url, ua, ip)
        target = self._rewrite(url)                                     # test only: a local fixture site
        if target is None:
            raise ValueError("no validated address to connect to")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None                                             # the gate follows redirects itself

        req = urllib.request.Request(target, method="GET", headers={"User-Agent": ua, "Accept": "*/*"})
        try:
            r = urllib.request.build_opener(NoRedirect).open(req, timeout=30)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            body = r.read(SCAN_BODY_CAP)
            return r.status if hasattr(r, "status") else r.code, {k.lower(): v for k, v in r.headers.items()}, body

    @staticmethod
    def tls_context():
        return ssl.create_default_context()                             # verifies the certificate for the host name

    def _pinned_get(self, url, ua, ip):
        """GET over TLS to exactly `ip`, with the URL's host as SNI, certificate name and Host header."""
        u = urllib.parse.urlsplit(url)
        host = u.hostname.lower().rstrip(".")
        ctx = self.tls_context()

        class Pinned(http.client.HTTPSConnection):
            def connect(self):
                raw = socket.create_connection((ip, 443), self.timeout)
                try:
                    self.sock = ctx.wrap_socket(raw, server_hostname=host)
                except Exception:
                    raw.close()
                    raise

        conn = Pinned(host, 443, timeout=30)
        try:
            conn.request("GET", (u.path or "/") + ("?" + u.query if u.query else ""),
                         headers={"User-Agent": ua, "Accept": "*/*"})
            r = conn.getresponse()
            body = r.read(SCAN_BODY_CAP)
            return r.status, {k.lower(): v for k, v in r.getheaders()}, body
        except http.client.HTTPException as e:
            raise OSError("bad HTTP response: %s" % e)
        finally:
            conn.close()

    def scan_gate_fetch(self, req, hosts, budget, log):
        url, ua = str(req.get("url", "")), str(req.get("user_agent", ""))
        asked = url
        if str(req.get("method", "GET")).upper() != "GET" or req.get("has_body"):
            log.append(("refused", req.get("method"), url, "only GET is allowed"))
            return {"error": "refused by the desk: only GET is allowed"}
        for _ in range(SCAN_MAX_REDIRECTS + 1):
            why, ip = self._scan_check(url, hosts)
            if why:
                log.append(("refused", "GET", url, why))
                return {"error": "refused by the desk: " + why}
            with budget["lock"]:
                budget["left"] -= 1
                if budget["left"] < 0:
                    log.append(("refused", "GET", url, "request budget used up"))
                    return {"error": "refused by the desk: request budget used up"}
            try:
                status, headers, body = self._scan_get(url, ua, ip)
            except (urllib.error.URLError, OSError, ValueError) as e:
                log.append(("failed", "GET", url, str(e)[:120]))
                return {"error": str(e)[:200]}
            log.append(("ok", "GET", url, status))
            loc = headers.get("location")
            if req.get("redirect", "follow") == "follow" and status in (301, 302, 303, 307, 308) and loc:
                url = urllib.parse.urljoin(url, loc)
                continue
            log.append(("served", "GET", asked, status))
            headers = {k: v for k, v in headers.items() if k not in ("set-cookie", "transfer-encoding", "content-encoding", "content-length")}
            return {"status": status, "headers": headers, "url": url, "body_b64": base64.b64encode(body).decode()}
        log.append(("refused", "GET", url, "too many redirects"))
        return {"error": "refused by the desk: too many redirects"}

    def _serve_gate(self, sock, hosts, budget, log):
        wlock = threading.Lock()

        def one(line):
            try:
                req = json.loads(line)
                out = dict(self.scan_gate_fetch(req, hosts, budget, log), id=req.get("id"))
            except (ValueError, AttributeError):
                return
            data = (json.dumps(out) + "\n").encode()
            with wlock:
                try:
                    sock.sendall(data)
                except OSError:
                    pass

        f = sock.makefile("rb")
        try:
            for line in f:
                threading.Thread(target=one, args=(line,), daemon=True).start()
        except (OSError, ValueError):
            pass

    @staticmethod
    def cli_version(cli):
        try:
            pkg = json.load(open(os.path.join(os.path.dirname(os.path.dirname(cli)), "package.json")))
            return pkg["version"] if pkg.get("name") == "aeorank-cli" else ""
        except (OSError, ValueError, KeyError):
            return ""

    def run_prospect_scan(self, prod, p):
        """Run aeorank-cli on the prospect's site through the gate. Returns the record to keep: either
        status ok with the score and up to 3 failing checks as facts, or status failed (no score)."""
        conf, sc = prod.scan_conf(), self.c.get("prospect_scanner") or {}
        cli = sc.get("cli", "")
        node = shutil.which(sc.get("node", "node"))
        version = self.cli_version(cli) if cli else ""

        def failed(why, **kw):
            return dict(status="failed", tool="aeorank-cli", tool_version=version, error=why[:300],
                        scanned_at=iso(self.clock.now()), **kw)

        if not cli or not os.path.isfile(cli) or not node or not version:
            return failed("aeorank-cli is not installed on the desk host (prospect_scanner in desk.json)")
        minimum = conf.get("min_cli_version", SCAN_MIN_CLI)
        if version_tuple(minimum) is None or version_tuple(minimum) < version_tuple(SCAN_MIN_CLI):
            minimum = SCAN_MIN_CLI                                      # a config may raise the floor, never lower it
        if cli_too_old(version, minimum):
            return failed(KNOWN_BUG, detail="aeorank-cli %s is older than %s (Sitemap Presence always 0, aeorank #33); nothing from it is quoted" % (version, minimum))
        try:
            url, hosts = self.scan_target(p)
        except ValueError as e:
            return failed(str(e))
        except (urllib.error.URLError, OSError) as e:
            return failed("source page unreadable: %s" % str(e)[:150])
        why = self.scan_url_problem(url, hosts)
        if why:
            return failed(why, url=url)
        timeout = int(conf.get("timeout_s", 240))
        max_pages = int(conf.get("max_pages", 20))
        budget = {"left": int(conf.get("max_requests", max_pages * 3 + 20)), "lock": threading.Lock()}
        log = []
        ours, theirs = socket.socketpair()
        work = tempfile.mkdtemp(prefix="aeorank-scan-")
        gate = urllib.parse.urljoin("file:", urllib.request.pathname2url(os.path.join(os.path.dirname(os.path.abspath(__file__)), "aeorank_gate.mjs")))
        cmd = [node, "--import", gate, cli, "scan", url, "--format", "json", "--no-files", "--max-pages", str(max_pages)]
        env = {"PATH": os.environ.get("PATH", ""), "HOME": work, "NO_COLOR": "1", "FLEET_SCAN_GATE_FD": str(theirs.fileno())}
        started = self.clock.now()
        try:
            proc = subprocess.Popen(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, pass_fds=(theirs.fileno(),))
            theirs.close()
            t = threading.Thread(target=self._serve_gate, args=(ours, hosts, budget, log), daemon=True)
            t.start()
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return failed("scan timed out after %ds" % timeout, url=url)
        finally:
            for s_ in (ours, theirs):
                try:
                    s_.close()
                except OSError:
                    pass
            shutil.rmtree(work, ignore_errors=True)
        try:
            doc = json.loads(out.decode("utf-8", "replace"))
        except ValueError:
            return failed("scanner gave no JSON (exit %s): %s" % (proc.returncode, err.decode("utf-8", "replace")[-150:]), url=url)
        if proc.returncode != 0 or not isinstance(doc, dict) or doc.get("error"):
            why = (doc.get("error") if isinstance(doc, dict) else "") or "exit %s" % proc.returncode
            return failed("scanner error: %s" % str(why)[:200], url=url)
        return self.scan_result(doc, log, url, version, started)

    def scan_result(self, doc, log, url, version, started):
        """Turn aeorank-cli's JSON into the record the desk keeps. Only what the scan measured becomes a fact."""
        def failed(why):
            return dict(status="failed", tool="aeorank-cli", tool_version=version, error=why, url=url, scanned_at=iso(self.clock.now()))

        if cli_too_old(version):
            return dict(failed(KNOWN_BUG), detail="aeorank-cli %s is older than %s (aeorank #33)" % (version, SCAN_MIN_CLI))
        if doc.get("version") and doc["version"] != version:
            return failed("the CLI reports version %s but its package says %s" % (doc["version"], version))
        refused = [x for x in log if x[0] == "refused"]
        score, dims, pages = doc.get("score"), doc.get("dimensions"), doc.get("pagesScanned", 0)
        home_ok = any(x[0] == "served" and x[2] in (url, url.rstrip("/")) and x[3] == 200 for x in log)
        if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100 or not isinstance(dims, list) or not dims:
            return failed("scanner output has no score")
        if not home_ok or not pages:
            return failed("the site's home page could not be read, so its score is not real")
        weight = {"high": 3, "medium": 2, "low": 1}

        def rank(d):
            w = d.get("weightPct", d.get("weight", 0))
            return (d.get("score", 0) / float(d.get("maxScore") or 10), -(weight.get(w, 0) if isinstance(w, str) else float(w or 0)))

        failing = sorted((d for d in dims if d.get("status") == "fail" and d.get("name")), key=rank)[:3]
        done = self.clock.now()
        measured = "%s, aeorank-cli %s scan of %s (%d pages)" % (iso(done), version, url, pages)
        facts = [{"kind": "score", "text": "Your site scored %d/100 in an AEOrank scan" % score, "value": "%d/100" % score, "measured": measured}]
        facts += [{"kind": "failing_check", "id": d.get("id", ""), "text": "Failing AEOrank check on your site: %s" % d["name"],
                   "value": d["name"], "measured": measured} for d in failing]
        return {"status": "ok", "tool": "aeorank-cli", "tool_version": version, "url": url, "scanned_at": iso(done),
                "started_at": iso(started), "score": score, "grade": doc.get("grade", ""), "pages": pages,
                "failing_checks": [{"id": d.get("id", ""), "name": d["name"], "score": d.get("score"), "max": d.get("maxScore")} for d in failing],
                "requests": sum(1 for x in log if x[0] == "ok"), "refused_requests": len(refused),
                "refused_sample": [[x[2], x[3]] for x in refused[:5]], "facts": facts}

    def resend(self, email, idem, tags=None):
        key = self.env.get("FLEET_DESK_RESEND_KEY")
        if not key:
            return {"sent": False, "why": "FLEET_DESK_RESEND_KEY not set"}
        doc = dict(email)
        if tags:
            doc["tags"] = tags
        req = urllib.request.Request(self.c.get("resend_base", "https://api.resend.com").rstrip("/") + "/emails",
                                     data=json.dumps(doc).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                              "User-Agent": "volent-fleet-desk/1", "Idempotency-Key": idem})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return {"sent": True, "id": json.loads(r.read()).get("id")}
        except urllib.error.HTTPError as e:
            return {"sent": False, "why": "HTTP %s %s" % (e.code, e.read()[:200].decode(errors="replace"))}
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"sent": False, "why": str(e)[:200]}

    def alert(self, prod, subject, ticket):
        """A short note to Vin only (never to a customer): a ticket needs a person."""
        to = self.c.get("digest_to", "")
        if "@" not in to:
            return
        text = "%s\n\nProduct: %s\nTicket: %s\nOpen the desk's admin view to answer it yourself. The fleet will not reply to this ticket." % (
            subject, prod.name(), ticket["id"])
        self.resend({"from": self.c["digest_from"], "to": [to], "subject": "[%s] %s" % (prod.name(), subject), "text": text},
                    "alert-%s-%s" % (prod.id, ticket["id"]))

    def volary_digest(self, doc):
        """The volary's daily digest (digest-v1): runs and spend per agent. Agents are named <product>-<role>."""
        now = self.clock.now()
        day = day_of(now)
        spend = {a.get("agent"): float(a.get("spent_usd") or 0) for a in ((doc.get("spend") or {}).get("agents") or [])}
        runs = (doc.get("runs") or {}).get("items") or []
        for pid, p in self.products.items():
            pre = pid + "-"
            p.s["spend_days"][day] = round(sum(v for k, v in spend.items() if k and k.startswith(pre)), 6)
            # "started" over-counts (one note per model turn in this image); completed = succeeded + failed.
            mine = [r for r in runs if (r.get("agent") or "").startswith(pre)]
            p.s["runs_days"][day] = {"completed": sum(int(r.get("succeeded", 0)) + int(r.get("failed", 0)) for r in mine),
                                     "failed": sum(int(r.get("failed", 0)) for r in mine),
                                     "refused": sum(int(r.get("refused", 0)) for r in mine)}
            p.st.save()
        shared = {k: v for k, v in spend.items() if k and not any(k.startswith(x + "-") for x in self.products)}
        rec = self.scoreboard_mail(doc, shared)
        return rec

    def scoreboard(self):
        now = self.clock.now()
        since = now - DAY
        pr = self.c.get("proof", {})
        start = pr.get("start", "")
        out = {"generated_at": iso(now), "proof": pr, "products": {}}
        if start:
            d0 = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            out["proof_day"] = int((now - d0) // DAY) + 1
        for pid, p in self.products.items():
            out["products"][pid] = p.scoreboard(since)
        tot = out["products"].values()
        out["total"] = {"paying_customers": sum(x["paying_customers"] for x in tot),
                        "revenue_usd": round(sum(x["revenue_usd"] for x in tot), 2),
                        "runs": sum(x["runs"] for x in tot), "receipts": sum(x["receipts"] for x in tot),
                        "model_spend_usd": round(sum(x["model_spend_usd"] for x in tot), 6)}
        return out

    def scoreboard_mail(self, doc, shared_spend):
        sb = self.scoreboard()
        L = []
        pr = sb.get("proof") or {}
        head = "Fleet scoreboard, %s" % sb["generated_at"][:10]
        if sb.get("proof_day"):
            head += " (day %d of the 7-day proof, %s to %s)" % (sb["proof_day"], pr.get("start"), pr.get("end"))
        L += [head, ""]
        t = sb["total"]
        L.append("All products: %d paying customers, $%.2f revenue, %d agent runs, %d receipts, $%.4f model spend" % (
            t["paying_customers"], t["revenue_usd"], t["runs"], t["receipts"], t["model_spend_usd"]))
        L.append("")
        needs = []
        for pid, x in sb["products"].items():
            cpc = ("$%.4f" % x["cost_per_customer_usd"]) if x["cost_per_customer_usd"] is not None else "n/a (no paying customers yet)"
            L += ["== %s" % x["product"],
                  "Paying customers: %d (new in 24 h: %d, canceled: %d)" % (x["paying_customers"], x["new_customers_24h"], x["canceled"]),
                  "Revenue: $%.2f" % x["revenue_usd"],
                  "Agent runs: %d (failed %d)   Receipts: %d   Approvals given: %d" % (x["runs"], x["runs_failed"], x["receipts"], x["approvals"]),
                  "Cost: model $%.4f + fixed $%.2f   Cost per paying customer: %s" % (x["model_spend_usd"], x["fixed_cost_usd"], cpc),
                  "Outreach: %(prospects)d prospects, %(sent)d sent, %(followups)d follow-ups, %(replies)d replies, %(meetings_asked)d meetings asked, %(unsubscribed)d unsubscribed" % x["outreach"]]
            w = {k: v for k, v in x["waiting_for_approval"].items() if v}
            if w:
                L.append("Waiting for your approval: " + ", ".join("%d %s" % (v, k) for k, v in w.items()))
                needs.append(pid)
            for e in x["escalations_open"]:
                L.append("NEEDS YOU: support ticket %s (%s): %s" % (e["ticket"], ", ".join(e["reasons"] or []) or "agent escalated", e["subject"]))
            for ptxt in x["posts_ready_to_paste"]:
                L.append("Approved post for %s (paste it yourself):\n  %s" % (ptxt["channel"], ptxt["text"].replace("\n", "\n  ")))
            L.append("")
        links = []
        for pid in needs:
            p = self.products[pid]
            for it in p.pending()[:25]:
                links.append("%s %s: %s\n  %s" % (p.name(), it["kind"], (it["subject"] or it["text"][:60]).replace("\n", " "), p.review_link(it)))
        if links:
            L += ["Review and approve (each link opens one email; nothing is sent until you press Approve):"] + links + [""]
        pend = (doc.get("approvals") or {}).get("pending")
        if shared_spend:
            L.append("Shared agents' spend today: $%.4f" % sum(shared_spend.values()))
        L.append("Volary: approvals pending on the volary itself: %s; model spend this month $%s." % (
            pend if pend is not None else "n/a", (doc.get("spend") or {}).get("month_total_usd", "n/a")))
        text = "\n".join(L)
        subj = "Scoreboard: %d paying, $%.2f revenue, %d waiting for you" % (
            t["paying_customers"], t["revenue_usd"], sum(sum(x["waiting_for_approval"].values()) for x in sb["products"].values()))
        rec = {"at": sb["generated_at"], "scoreboard": sb, "text": text}
        if "@" not in self.c.get("digest_to", ""):
            sent = {"sent": False, "why": "digest_to not set"}
        else:
            sent = self.resend({"from": self.c["digest_from"], "to": [self.c["digest_to"]], "subject": subj, "text": text},
                               "scoreboard-" + day_of(self.clock.now()))
        rec["email"] = sent
        self.dg.s.setdefault("digests", []).append({"at": rec["at"], "email": sent, "total": sb["total"]})
        self.dg.s["digests"] = self.dg.s["digests"][-60:]
        self.dg.save()
        return rec


def to_csv(p):
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=FIELDS, extrasaction="ignore")
    w.writeheader()
    for x in sorted(p.s["prospects"].values(), key=lambda x: x["created_at"]):
        row = dict(x)
        for k in ("first_sent_at", "followup_sent_at", "replied_at", "suppressed_at", "created_at"):
            row[k] = iso(row.get(k))
        w.writerow(row)
    return out.getvalue()


# ------------------------------------------------------------------ HTTP
PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>%s</title><style>body{font:15px/1.5 system-ui,sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem}
pre{white-space:pre-wrap;background:#f4f4f2;padding:1rem;border-radius:6px}button{font:inherit;padding:.5rem 1.2rem;margin-right:.5rem}</style></head><body>%s</body></html>"""


def make_handler(desk, test_clock):
    env = desk.env

    class H(BaseHTTPRequestHandler):
        server_version = "volent-fleet-desk/1"

        def log_message(self, fmt, *a):
            sys.stderr.write("%s %s\n" % (iso(time.time()), fmt % a))

        def reply(self, code, doc, ctype="application/json"):
            b = doc.encode() if isinstance(doc, str) else json.dumps(doc).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
                self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b)

        def page(self, code, title, body):
            return self.reply(code, PAGE % (html.escape(title), body), "text/html; charset=utf-8")

        def authed(self, value):
            got = self.headers.get("Authorization", "")
            return bool(value) and len(value) >= 16 and hmac.compare_digest(got, "Bearer " + value)

        def body(self):
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                out = b""
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        self.rfile.readline()
                        return out
                    out += self.rfile.read(size)
                    self.rfile.readline()
                    if len(out) > 262144:
                        raise ValueError("too large")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 262144:
                raise ValueError("too large")
            return self.rfile.read(n)

        def split(self):
            parts = [x for x in urllib.parse.urlsplit(self.path).path.split("/") if x]
            return parts

        # ------------------------------------------------ GET
        def do_GET(self):
            parts = self.split()
            if not parts:
                return self.reply(200, {"service": "volent-fleet-desk", "products": sorted(desk.products)})
            if parts[0] == "u" and len(parts) == 3:
                return self.unsubscribe(parts[1], parts[2])
            if parts[0] == "r" and len(parts) == 3:
                return self.review(parts[1], parts[2], None)
            if parts[0] == "admin":
                if not self.authed(env.get("FLEET_DESK_ADMIN_TOKEN")):
                    return self.reply(401, {"error": "unauthorized"})
                with LOCK:
                    if parts[1:] == ["scoreboard"]:
                        return self.reply(200, desk.scoreboard())
                    if len(parts) >= 3 and parts[1] in desk.products:
                        p = desk.products[parts[1]]
                        if parts[2] == "items":
                            st = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("status", ["pending"])[0]
                            return self.reply(200, {"items": [i for i in p._ordered("items") if st == "all" or i["status"] == st]})
                        if parts[2] == "report":
                            return self.reply(200, {k: p.s[k] for k in ("prospects", "items", "customers", "tickets", "spend_days", "runs_days", "records")}
                                              | {"suppressed_count": len(p.s["suppressed"])})
                        if parts[2] == "export.csv":
                            return self.reply(200, to_csv(p), "text/csv; charset=utf-8")
                return self.reply(404, {"error": "not_found"})
            return self.reply(404, {"error": "not_found"})

        def unsubscribe(self, pid, tok):
            p = desk.products.get(pid)
            ref = p.link_ref("unsub", urllib.parse.unquote(tok)) if p else None
            if not ref:
                return self.page(403, "Not valid", "<p>This unsubscribe link is not valid.</p>")
            with LOCK:
                if ref.startswith("p."):
                    pr = p.s["prospects"].get(ref[2:])
                    p.suppress(pr["contact_email"] if pr else "", "unsubscribe_link", ref)
                else:
                    c = p.s["customers"].get(ref[2:])
                    p.suppress(c.get("email") if c else "", "unsubscribe_link", ref)
                p.st.save()
            return self.page(200, "Unsubscribed", "<p>Done. You will get no more of these emails from %s.</p>" % html.escape(p.name()))

        def review(self, pid, tok, form):
            p = desk.products.get(pid)
            if not p:
                return self.page(404, "Not found", "<p>Not found.</p>")
            with LOCK:
                it, why = p.review_check(tok)
                if not it:
                    return self.page(403, "Link not valid", "<p>%s</p>" % html.escape(why))
                if form is not None:
                    dec = form.get("decision", [""])[0]
                    code, out = p.decide(it["id"], dec, form.get("sha256", [""])[0], "review_link")
                    p.st.save()
                    return self.page(code, "Decision", "<p>%s</p>" % html.escape(
                        "Approved. The sender agent sends it on its next run." if out.get("status") == "approved" else
                        "Approved. Post it yourself; the fleet never posts." if out.get("status") == "approved_to_post" else
                        "Rejected. It will not be sent." if out.get("status") == "rejected" else json.dumps(out)))
                e = it.get("email") or {}
                head = "<p><b>%s</b> %s, status <b>%s</b></p>" % (html.escape(p.name()), html.escape(it["kind"]), html.escape(it["status"]))
                if e:
                    head += "<p>To: %s<br>From: %s<br>Subject: %s</p>" % tuple(html.escape(x) for x in (", ".join(e["to"]), e["from"], e["subject"]))
                body = head + "<pre>%s</pre>" % html.escape(it["text"])
                if it["status"] == "pending":
                    body += ('<form method="post"><input type="hidden" name="sha256" value="%s">'
                             '<button name="decision" value="approved">Approve</button><button name="decision" value="rejected">Reject</button></form>'
                             '<p>sha256 %s</p>' % (it["sha256"], it["sha256"]))
                return self.page(200, "Review", body)

        # ------------------------------------------------ POST
        def do_POST(self):
            parts = self.split()
            try:
                raw = self.body()
            except ValueError:
                return self.reply(413, {"error": "too_large"})
            if len(parts) == 3 and parts[0] == "u":
                return self.unsubscribe(parts[1], parts[2])               # RFC 8058 one-click
            if len(parts) == 3 and parts[0] == "r":
                return self.review(parts[1], parts[2], urllib.parse.parse_qs(raw.decode(errors="replace")))
            if parts == ["api", "digest"]:
                if not self.authed(env.get("FLEET_DESK_DIGEST_TOKEN")):
                    return self.reply(401, {"error": "unauthorized"})
                try:
                    doc = json.loads(raw or b"{}")
                except ValueError:
                    return self.reply(400, {"error": "bad_json"})
                with LOCK:
                    rec = desk.volary_digest(doc)
                return self.reply(200, {"received": True, "email": rec["email"]})
            if parts == ["test", "clock"] and test_clock:
                if not self.authed(env.get("FLEET_DESK_ADMIN_TOKEN")):
                    return self.reply(401, {"error": "unauthorized"})
                with LOCK:
                    desk.clock.advance(float(json.loads(raw)["advance_days"]))
                return self.reply(200, {"now": iso(desk.clock.now())})
            if parts and parts[0] == "admin":
                return self.admin_post(parts, raw)
            if len(parts) >= 2 and parts[0] in desk.products:
                p = desk.products[parts[0]]
                if parts[1] == "hooks":
                    return self.hook(p, parts[2:], raw)
                if parts[1] == "api":
                    return self.agent_api(p, "/".join(parts[2:]), raw)
            return self.reply(404, {"error": "not_found"})

        def admin_post(self, parts, raw):
            if not self.authed(env.get("FLEET_DESK_ADMIN_TOKEN")):
                return self.reply(401, {"error": "unauthorized"})
            try:
                a = json.loads(raw or b"{}")
            except ValueError:
                return self.reply(400, {"error": "bad_json"})
            if len(parts) < 3 or parts[1] not in desk.products:
                return self.reply(404, {"error": "not_found"})
            p = desk.products[parts[1]]
            with LOCK:
                if parts[2] == "items" and len(parts) == 5 and parts[4] == "decide":
                    code, out = p.decide(parts[3], a.get("decision"), a.get("sha256"), "admin_api")
                elif parts[2] == "items" and len(parts) == 5 and parts[4] == "posted":
                    it = p.s["items"].get(parts[3])
                    if not it or it["status"] != "approved_to_post":
                        code, out = 409, {"error": "not an approved post"}
                    else:
                        it.update(posted_at=p.now(), posted_url=(a.get("url") or "")[:300])
                        code, out = 200, {"posted": True}
                elif parts[2] == "tickets" and len(parts) == 5 and parts[4] == "close":
                    t = p.s["tickets"].get(parts[3])
                    code, out = (404, {"error": "unknown_ticket"}) if not t else (200, {"closed": True})
                    if t:
                        t.update(status="closed_by_person", closed_at=p.now())
                elif parts[2] == "records":                 # result of an independent verify-record run
                    rec = {"at": iso(p.now()), "verified": bool(a.get("verified")), "image": str(a.get("image", ""))[:80],
                           "agents": a.get("agents", [])[:40]}
                    p.s["records"].append(rec)
                    p.s["records"] = p.s["records"][-30:]
                    code, out = 200, rec
                else:
                    code, out = 404, {"error": "not_found"}
                p.st.save()
            return self.reply(code, out)

        def hook(self, p, rest, raw):
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            with LOCK:
                if rest == ["resend"]:
                    wid, why = verify_standard(p.secret("RESEND_WEBHOOK_SECRET"), hdrs, raw, "svix")
                    if not wid:
                        return self.reply(401, {"error": "webhook_refused", "detail": why})
                    if wid in p.s["webhook_ids"]:
                        return self.reply(200, {"duplicate": True})
                    try:
                        out = p.resend_event(json.loads(raw))
                    except ValueError:
                        return self.reply(400, {"error": "bad_json"})
                elif rest == ["stripe"]:
                    ok, why = verify_stripe(p.secret("STRIPE_WEBHOOK_SECRET"), self.headers.get("Stripe-Signature", ""), raw)
                    if not ok:
                        return self.reply(401, {"error": "webhook_refused", "detail": why})
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        return self.reply(400, {"error": "bad_json"})
                    wid = "stripe:" + str(ev.get("id", ""))
                    if wid in p.s["webhook_ids"]:
                        return self.reply(200, {"duplicate": True})
                    out = p.stripe_event(ev)
                elif rest == ["usage"]:
                    wid, why = verify_standard(p.secret("USAGE_HOOK_SECRET"), hdrs, raw, "webhook")
                    if not wid:
                        return self.reply(401, {"error": "webhook_refused", "detail": why})
                    if wid in p.s["webhook_ids"]:
                        return self.reply(200, {"duplicate": True})
                    try:
                        code, out = p.usage_event(json.loads(raw))
                    except ValueError:
                        return self.reply(400, {"error": "bad_json"})
                    if code != 200:
                        return self.reply(code, out)
                else:
                    return self.reply(404, {"error": "not_found"})
                p.s["webhook_ids"][wid] = time.time()
                for q in desk.products.values():
                    q.st.save()
            return self.reply(200, out)

        def agent_api(self, p, route, raw):
            if not self.authed(p.secret("AGENT_TOKEN")):
                return self.reply(401, {"error": "unauthorized"})
            try:
                a = json.loads(raw or b"{}")
            except ValueError:
                return self.reply(400, {"error": "bad_json"})
            if route == "write/next":
                p.prepare_write(LOCK)
            routes = {"prospects": lambda: p.add_prospect(a), "write/next": p.next_write, "draft": lambda: p.save_draft(a),
                      "followup/next": p.next_followup, "onboarding/next": p.next_onboarding,
                      "report/next": p.next_report, "marketing/next": p.next_marketing, "post": lambda: p.save_post(a),
                      "support/next": p.next_ticket, "support/escalate": lambda: p.escalate(a), "support/reply": lambda: p.save_reply(a),
                      "send/next": p.next_send, "send/dispatch": lambda: p.dispatch(a)}
            fn = routes.get(route)
            if not fn:
                return self.reply(404, {"error": "not_found"})
            with LOCK:
                code, doc = fn()
                p.st.save()
            return self.reply(code, doc)

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["serve", "export"])
    ap.add_argument("--data", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--product")
    ap.add_argument("--port", type=int, default=4091)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--test-clock", action="store_true", help="test only: allow POST /test/clock")
    A = ap.parse_args()
    conf = json.load(open(A.config))
    names = ["FLEET_DESK_ADMIN_TOKEN", "FLEET_DESK_DIGEST_TOKEN", "FLEET_DESK_LINK_SECRET", "FLEET_DESK_RESEND_KEY"]
    for pid in conf["products"]:
        pre = "FLEET_%s_" % re.sub(r"[^A-Z0-9]", "_", pid.upper())
        names += [pre + k for k in ("AGENT_TOKEN", "RESEND_WEBHOOK_SECRET", "STRIPE_WEBHOOK_SECRET", "USAGE_HOOK_SECRET")]
    env = {k: os.environ.get(k, "") for k in names}
    os.makedirs(A.data, mode=0o700, exist_ok=True)
    clock = Clock(A.data, A.test_clock)
    if A.cmd == "export":
        env["FLEET_DESK_LINK_SECRET"] = env["FLEET_DESK_LINK_SECRET"] or "export-only-not-a-secret"
        sys.stdout.write(to_csv(Desk(A.data, A.config, env, clock).products[A.product]))
        return
    must = ["FLEET_DESK_ADMIN_TOKEN", "FLEET_DESK_DIGEST_TOKEN", "FLEET_DESK_LINK_SECRET"] + \
           ["FLEET_%s_AGENT_TOKEN" % re.sub(r"[^A-Z0-9]", "_", pid.upper()) for pid in conf["products"]]
    for k in must:
        if len(env[k]) < 16:
            sys.exit("fleet_desk: %s must be set (at least 16 characters)" % k)
    desk = Desk(A.data, A.config, env, clock)
    srv = ThreadingHTTPServer((A.bind, A.port), make_handler(desk, A.test_clock))
    sys.stderr.write("fleet desk on http://%s:%d, products %s, data %s\n" % (A.bind, A.port, ",".join(desk.products), A.data))
    srv.serve_forever()


if __name__ == "__main__":
    main()
