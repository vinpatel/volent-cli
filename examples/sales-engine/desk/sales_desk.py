#!/usr/bin/env python3
"""The sales desk: the sales engine's CRM, outbox rules and webhook receiver.

Standard library only. State is files in one directory (production: /data/sales
on the machine that runs it): state.json, written atomically, and events.jsonl,
an append-only history. No database.

A volary runs no host code and has no file tool, so the agents keep their
shared state here and reach it through authenticated `http` tools, the same
pattern AEOrank uses. The desk also enforces the rules a model must not be
trusted with: sources on an allow list, contact emails that really appear on
the source page, draft lint (banned phrases, unmeasured numbers), the footer
(unsubscribe line and postal address), the daily send cap, the suppression
list, signed unsubscribe links and signed Resend webhooks.

The outbox. Every draft waits here until a person approves that exact email,
for as long as it takes: an approval is not tied to an agent run, so the
volary's one-hour run limit no longer matters. An approval is bound to the
sha256 of the email as it will be sent; at send time the desk recomputes it and
refuses anything that changed, anything to a suppressed address and anything
over the daily cap. The sender agent asks for the next approved email and tells
the desk to send it; the desk sends it through Resend with a key only the desk
holds. Approve with the admin API (POST /api/admin/drafts/<id>/decide) or the
signed review link in the daily digest.

Configuration is environment variables (secrets) and a JSON file (rules):
  SALES_DESK_AGENT_TOKEN      bearer token the agents' tools carry
  SALES_DESK_DIGEST_TOKEN     bearer token the volary's daily digest carries
  SALES_DESK_ADMIN_TOKEN      bearer token for report and CSV export
  SALES_DESK_UNSUB_SECRET     HMAC key for unsubscribe links
  RESEND_WEBHOOK_SECRET       whsec_... signing secret of the Resend webhook
  RESEND_API_KEY              Resend key: approved emails and the digest (RESEND_DIGEST_KEY still read)
  --config rules.json         see config.example.json

Run:  python3 -I sales_desk.py serve --data /data/sales --config rules.json --port 4091
      python3 -I sales_desk.py export --data /data/sales > crm.csv
"""
import argparse
import base64
import html
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SALES_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

LOCK = threading.Lock()
DAY = 86400
WEBHOOK_WINDOW_S = 300
FIELDS = ["id", "name", "website", "contact_email", "contact_url", "source_url", "segment", "country",
          "status", "personal_line", "first_sent_at", "first_resend_id", "followup_sent_at",
          "followup_resend_id", "replied_at", "meeting_asked", "suppressed_at", "suppressed_why", "created_at"]


# ------------------------------------------------------------------ store
class Store:
    def __init__(self, data):
        self.dir = data
        os.makedirs(data, mode=0o700, exist_ok=True)
        self.path = os.path.join(data, "state.json")
        self.s = json.load(open(self.path)) if os.path.exists(self.path) else {
            "prospects": {}, "drafts": {}, "suppressed": {}, "webhook_ids": {}, "digests": [], "clock_offset": 0,
            "handed": {}}

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def event(self, what, **kw):
        kw.update(event=what, at=self.now())
        with open(os.path.join(self.dir, "events.jsonl"), "a") as f:
            f.write(json.dumps(kw, sort_keys=True) + "\n")

    def now(self):
        return time.time() + self.s.get("clock_offset", 0)


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else ""


def day_of(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def domain(url):
    h = urllib.parse.urlsplit(url).hostname or ""
    return h[4:] if h.startswith("www.") else h


# ------------------------------------------------------------------ rules
class Rules:
    def __init__(self, path):
        c = json.load(open(path))
        self.c = c
        self.source_hosts = set(c["source_hosts"])
        self.source_rewrite = c.get("source_rewrite", {})       # test only: https://host:port -> http://127.0.0.1:port
        self.daily_send_cap = int(c.get("daily_send_cap", 20))
        self.daily_new_prospects = int(c.get("daily_new_prospects", 10))
        self.followup_after_days = int(c.get("followup_after_days", 4))
        self.banned = [b.lower() for b in c["banned_phrases"]]
        self.facts = c["measured_facts"]                       # [{"text","value","measured"}]
        self.sender = c["sender"]                              # {"from","reply_to","name","postal_address"}
        self.public_url = c["public_url"].rstrip("/")          # where unsubscribe links point
        self.unsub_mailto = c.get("unsubscribe_mailto", "")
        self.digest_to = c["digest_to"]
        self.resend_base = c.get("resend_base", "https://api.resend.com").rstrip("/")
        self.resend_ca = c.get("resend_ca")                    # test only: the rig's CA
        self.meeting_words = c.get("meeting_words", ["call", "meeting", "calendar", "book", "chat", "talk"])
        self.unsub_words = c.get("unsubscribe_words", ["unsubscribe", "remove me", "stop", "not interested"])

    def allowed_numbers(self):
        out = set()
        for f in self.facts:
            out.update(re.findall(r"\d+(?:[.,]\d+)?", f["value"]))
        return out


# ------------------------------------------------------------------ checks
def fetch_source(rules, url):
    for pre, local in rules.source_rewrite.items():
        if url.startswith(pre):
            url = local + url[len(pre):]
    req = urllib.request.Request(url, headers={"User-Agent": "volent-sales-desk/1 (source check)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read(2_000_000).decode("utf-8", "replace")


def lint(rules, subject, body, kind):
    """Problems with a draft, as a list of sentences. Empty list = ok."""
    p = []
    text = (subject + "\n" + body).lower()
    for b in rules.banned:
        if b in text:
            p.append("contains a banned phrase: %r" % b)
    allowed = rules.allowed_numbers()
    for n in re.findall(r"(?<![\w.])\d+(?:[.,]\d+)?", subject + " " + body):
        if n not in allowed:
            p.append("number %s is not in the measured facts (each number must be measured and dated)" % n)
    if len(subject) > 90:
        p.append("subject longer than 90 characters")
    words = len(body.split())
    if words > (90 if kind == "followup" else 160):
        p.append("body too long (%d words)" % words)
    if "unsubscribe" in body.lower():
        p.append("leave the unsubscribe line out: the desk adds the footer")
    return p


def email_sha(e):
    """sha256 of the email exactly as it will be sent: what an approval is bound to."""
    canon = {k: e.get(k) for k in ("from", "to", "reply_to", "subject", "text", "headers")}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def review_mac(secret, did, sha, exp):
    return base64.urlsafe_b64encode(hmac.new(secret.encode(), ("review:%s:%s:%s" % (did, sha, exp)).encode(),
                                             hashlib.sha256).digest()[:16]).decode().rstrip("=")


def unsub_token(secret, pid):
    mac = hmac.new(secret.encode(), ("unsub:" + pid).encode(), hashlib.sha256).digest()[:16]
    return pid + "." + base64.urlsafe_b64encode(mac).decode().rstrip("=")


def unsub_check(secret, token):
    pid, _, _ = token.partition(".")
    return pid if pid and hmac.compare_digest(unsub_token(secret, pid), token) else None


def verify_svix(secret, headers, body):
    """Resend signs webhooks with Svix (the Standard Webhooks scheme, svix-* header names)."""
    wid = headers.get("svix-id") or headers.get("webhook-id")
    ts = headers.get("svix-timestamp") or headers.get("webhook-timestamp")
    sig = headers.get("svix-signature") or headers.get("webhook-signature")
    if not (wid and ts and sig and secret):
        return None, "missing signature headers"
    try:
        if abs(time.time() - int(ts)) > WEBHOOK_WINDOW_S:
            return None, "stale timestamp"
    except ValueError:
        return None, "bad timestamp"
    key = base64.b64decode(secret.split("_", 1)[1] if secret.startswith("whsec_") else secret)
    want = base64.b64encode(hmac.new(key, ("%s.%s." % (wid, ts)).encode() + body, hashlib.sha256).digest()).decode()
    for part in sig.split():
        v, _, s = part.partition(",")
        if v == "v1" and hmac.compare_digest(s, want):
            return wid, None
    return None, "bad signature"


# ------------------------------------------------------------------ the desk
class Desk:
    def __init__(self, store, rules, env):
        self.st, self.r, self.env = store, rules, env

    @property
    def s(self):
        return self.st.s

    def sent_today(self):
        today = day_of(self.st.now())
        return sum(1 for d in self.s["drafts"].values() if d.get("sent_at") and day_of(d["sent_at"]) == today)

    def suppressed(self, email):
        return (email or "").lower() in self.s["suppressed"]

    # --- prospector
    def add_prospect(self, a):
        need = ["name", "website", "source_url"]
        miss = [k for k in need if not a.get(k)]
        if miss:
            return 422, {"error": "missing", "fields": miss}
        src = a["source_url"]
        if urllib.parse.urlsplit(src).scheme != "https" or (urllib.parse.urlsplit(src).hostname or "") not in self.r.source_hosts:
            return 422, {"error": "source_not_allowed", "detail": "source_url must be https on an allowed public source"}
        today = day_of(self.st.now())
        if sum(1 for p in self.s["prospects"].values() if day_of(p["created_at"]) == today) >= self.r.daily_new_prospects:
            return 429, {"error": "daily_prospect_limit", "limit": self.r.daily_new_prospects}
        dom = domain(a["website"])
        email = (a.get("contact_email") or "").strip().lower()
        if email and not SALES_EMAIL.fullmatch(email):
            return 422, {"error": "bad_email", "detail": "one address, exactly as written on the source page"}
        su = urllib.parse.urlsplit(src)
        if su.query or su.fragment or (email and email.split("@")[0] + "@" in urllib.parse.unquote(src).lower()):
            return 422, {"error": "source_not_allowed", "detail": "source_url must be the listing page itself (no query or fragment, no address in it)"}
        for p in self.s["prospects"].values():
            if p["domain"] == dom or (email and p.get("contact_email") == email):
                return 200, {"saved": False, "duplicate": p["id"]}
        if email:
            try:
                page = fetch_source(self.r, src).lower()
            except (urllib.error.URLError, OSError) as e:
                return 422, {"error": "source_unreadable", "detail": str(e)[:200]}
            on_page = {m.group(0).rstrip(".") for m in SALES_EMAIL.finditer(html.unescape(urllib.parse.unquote(page)))}
            if email not in on_page:                 # whole addresses only: part of a longer one is a guess
                self.st.event("prospect_refused", why="email_not_on_source", source_url=src)
                return 422, {"error": "email_not_on_source",
                             "detail": "the contact email must appear on the source page; never guess an address"}
        if email and self.suppressed(email):
            return 200, {"saved": False, "suppressed": True}
        pid = "p_" + secrets.token_hex(4)
        self.s["prospects"][pid] = {
            "id": pid, "name": a["name"][:120], "website": a["website"], "domain": dom, "contact_email": email,
            "contact_url": a.get("contact_url", ""), "source_url": src, "segment": a.get("segment", ""),
            "country": a.get("country", ""), "status": "new" if email else "contact_form_only",
            "created_at": self.st.now()}
        self.st.event("prospect_added", id=pid, source_url=src)
        return 201, {"saved": True, "prospect_id": pid}

    # --- researcher
    def next_research(self):
        for p in self._ordered():
            if p["status"] == "new":
                return 200, {"prospect_id": p["id"], "name": p["name"], "website": p["website"],
                             "slug": urllib.parse.urlsplit(p["source_url"]).path.rstrip("/").rsplit("/", 1)[-1]}
        return 200, {"done": True}

    def save_note(self, a):
        p = self.s["prospects"].get(a.get("prospect_id", ""))
        if not p:
            return 404, {"error": "unknown_prospect"}
        line = (a.get("line") or "").strip()
        if not line or len(line) > 240:
            return 422, {"error": "line must be 1 to 240 characters"}
        p.update(personal_line=line, status="researched")
        self.st.event("researched", id=p["id"])
        return 200, {"noted": True, "prospect_id": p["id"]}

    # --- writer
    def next_write(self):
        for p in self._ordered():
            if p["status"] == "researched" and not self.suppressed(p["contact_email"]):
                return 200, {"prospect_id": p["id"], "company": p["name"], "personal_line": p["personal_line"],
                             "kind": "first", "facts": self.r.facts, "story": self.r.c.get("story", "")}
        return 200, {"done": True}

    def save_draft(self, a):
        p = self.s["prospects"].get(a.get("prospect_id", ""))
        if not p:
            return 404, {"error": "unknown_prospect"}
        if "NOT SET" in self.r.sender["postal_address"] or "POSTAL_ADDRESS_TODO" in self.r.sender["postal_address"]:
            return 503, {"error": "postal_address_not_set", "detail": "CAN-SPAM: set the sender's postal address before drafting"}
        kind = a.get("kind", "first")
        if kind not in ("first", "followup"):
            return 422, {"error": "kind must be first or followup"}
        subject, body = (a.get("subject") or "").strip(), (a.get("body") or "").strip()
        problems = lint(self.r, subject, body, kind)
        if problems:
            self.st.event("draft_refused", id=p["id"], problems=problems)
            return 422, {"error": "draft_refused", "problems": problems}
        if kind == "first" and p["status"] != "researched":
            return 409, {"error": "not_ready", "status": p["status"]}
        if kind == "followup" and not self._followup_due(p):
            return 409, {"error": "followup_not_due"}
        did = "d_" + secrets.token_hex(4)
        token = unsub_token(self.env["SALES_DESK_UNSUB_SECRET"], p["id"])
        link = "%s/u/%s" % (self.r.public_url, token)
        snd = self.r.sender
        footer = ("\n\n--\n%s\n%s\nYou are getting this because %s is listed at %s. "
                  "To stop all email from us, reply \"unsubscribe\" or open %s" %
                  (snd["name"], snd["postal_address"], p["name"], p["source_url"], link))
        if kind == "followup" and p.get("first_subject"):
            subject = "Re: " + p["first_subject"]
        for old in self.s["drafts"].values():         # a newer draft replaces one still waiting
            if old["prospect_id"] == p["id"] and old["kind"] == kind and old.get("status") == "pending":
                old.update(status="superseded", superseded_by=did)
        d = {"id": did, "prospect_id": p["id"], "kind": kind, "subject": subject, "text": body + footer,
             "unsub_link": link, "created_at": self.st.now(), "status": "pending"}
        d["email"] = self._email(d, p)
        d["sha256"] = email_sha(d["email"])
        self.s["drafts"][did] = d
        if kind == "first":
            p.update(status="drafted", first_subject=subject)
        self.st.event("drafted", id=p["id"], draft=did, kind=kind, sha256=d["sha256"])
        return 201, {"saved": True, "draft_id": did, "status": "waiting for approval"}

    # --- the outbox: approve, then send
    def _email(self, d, p):
        heads = {"List-Unsubscribe": "<%s>" % d["unsub_link"] + (", <mailto:%s>" % self.r.unsub_mailto if self.r.unsub_mailto else ""),
                 "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
        return {"from": self.r.sender["from"], "to": [p["contact_email"]], "reply_to": self.r.sender["reply_to"],
                "subject": d["subject"], "text": d["text"], "headers": heads}

    def decide(self, did, decision, sha, by):
        d = self.s["drafts"].get(did)
        if not d:
            return 404, {"error": "unknown_draft"}
        if decision not in ("approved", "rejected"):
            return 422, {"error": "decision must be approved or rejected"}
        if d.get("status") != "pending":
            return 409, {"error": "not_pending", "status": d.get("status")}
        if not sha or not hmac.compare_digest(sha, d["sha256"]):
            return 409, {"error": "sha256_mismatch", "detail": "approve the email exactly as shown; it is bound to its sha256"}
        d.update(status=decision, decided_at=self.st.now(), decided_by=by, decided_sha256=sha)
        self.st.event("decided", draft=did, decision=decision, by=by, sha256=sha)
        return 200, {"draft_id": did, "status": decision}

    def _blocked(self, d):
        p = self.s["prospects"][d["prospect_id"]]
        if email_sha(d["email"]) != d.get("decided_sha256"):
            return "changed_after_approval", True
        if self.suppressed(p["contact_email"]) or p.get("suppressed_at"):
            return "suppressed", True
        if d["kind"] == "followup" and (p.get("replied_at") or p.get("followup_sent_at")):
            return "replied_or_already_followed_up", True
        if self.sent_today() >= self.r.daily_send_cap:
            return "daily cap reached (%d)" % self.r.daily_send_cap, False
        return None, False

    def next_send(self):
        wait = []
        for d in sorted(self.s["drafts"].values(), key=lambda d: d["created_at"]):
            if d.get("status") != "approved":
                continue
            why, final = self._blocked(d)
            if why and final:
                d.update(status="dropped", dropped=why)
                if why == "suppressed":
                    self.s["prospects"][d["prospect_id"]]["status"] = "suppressed"
                continue
            if why:
                wait.append(why)
                continue
            return 200, {"draft_id": d["id"], "kind": d["kind"], "subject": d["subject"]}
        return 200, {"done": True, "reason": (", ".join(sorted(set(wait))) + "; approved emails wait") if wait else "nothing approved to send",
                     "waiting_for_approval": sum(1 for d in self.s["drafts"].values() if d.get("status") == "pending")}

    def dispatch(self, a):
        d = self.s["drafts"].get(a.get("draft_id", ""))
        if not d:
            return 404, {"error": "unknown_draft"}
        if d.get("status") == "sent":
            return 200, {"sent": True, "already": True, "resend_id": d["resend_id"]}
        if d.get("status") != "approved":
            self.st.event("dispatch_refused", draft=d["id"], why="not_approved")
            return 409, {"error": "not_approved", "status": d.get("status"), "detail": "only emails a person approved are sent"}
        why, final = self._blocked(d)
        if why:
            if final:
                d.update(status="dropped", dropped=why)
            return 409, {"error": why}
        res = self._resend(dict(d["email"], tags=[{"name": "draft", "value": d["id"]}, {"name": "kind", "value": d["kind"]}]),
                           "sales-" + d["id"])
        if not res.get("sent"):
            return 502, {"error": "resend_failed", "detail": res.get("why")}
        d["status"] = "sent"
        out = self.record_sent({"draft_id": d["id"], "resend_id": res["id"]})[1]
        out.update(sent=True, draft_id=d["id"], resend_id=res["id"])
        return 200, out

    def record_sent(self, a):
        d = self.s["drafts"].get(a.get("draft_id", ""))
        rid = a.get("resend_id", "")
        if not d or not rid:
            return 422, {"error": "draft_id and resend_id required"}
        if d.get("sent_at"):
            return 200, {"recorded": True, "already": True}
        d.update(sent_at=self.st.now(), resend_id=rid)
        p = self.s["prospects"][d["prospect_id"]]
        if d["kind"] == "first":
            p.update(status="sent", first_sent_at=d["sent_at"], first_resend_id=rid)
        else:
            p.update(status="followed_up", followup_sent_at=d["sent_at"], followup_resend_id=rid)
        self.st.event("sent", id=p["id"], draft=d["id"], kind=d["kind"], resend_id=rid)
        return 200, {"recorded": True, "sent_today": self.sent_today()}

    def _has_followup(self, p):
        return any(d["prospect_id"] == p["id"] and d["kind"] == "followup" and d.get("status") in ("pending", "approved", "sent")
                   for d in self.s["drafts"].values())

    def _followup_due(self, p):
        return (p["status"] == "sent" and p.get("first_sent_at") and not p.get("replied_at") and not self._has_followup(p)
                and not p.get("suppressed_at") and not self.suppressed(p["contact_email"])
                and self.st.now() - p["first_sent_at"] >= self.r.followup_after_days * DAY)

    def next_followup(self):
        for p in self._ordered():
            if self._followup_due(p):
                return 200, {"prospect_id": p["id"], "company": p["name"], "kind": "followup",
                             "first_subject": p.get("first_subject", ""), "personal_line": p.get("personal_line", ""),
                             "days_since": int((self.st.now() - p["first_sent_at"]) // DAY)}
        return 200, {"done": True, "reason": "no follow-up due"}

    # --- unsubscribe, replies, bounces
    def suppress(self, email, why, pid=None):
        email = (email or "").lower()
        if email:
            self.s["suppressed"][email] = {"at": self.st.now(), "why": why}
        for p in self.s["prospects"].values():
            if (pid and p["id"] == pid) or (email and p["contact_email"] == email):
                p.update(suppressed_at=self.st.now(), suppressed_why=why, status="suppressed")
                if p["contact_email"]:
                    self.s["suppressed"][p["contact_email"]] = {"at": self.st.now(), "why": why}
        self.st.event("suppressed", email_sha256=hashlib.sha256(email.encode()).hexdigest()[:16], why=why, id=pid)

    def resend_event(self, ev):
        t, d = ev.get("type", ""), ev.get("data") or {}
        if t in ("email.bounced", "email.complained"):
            for addr in d.get("to") or []:
                self.suppress(addr, t)
            return {"handled": t}
        if t == "email.received":
            sender = (d.get("from") or "")
            m = re.search(r"[\w.+-]+@[\w.-]+", sender)
            addr = m.group(0).lower() if m else ""
            text = ((d.get("subject") or "") + "\n" + (d.get("text") or "")).lower()
            for p in self.s["prospects"].values():
                if p["contact_email"] and p["contact_email"] == addr:
                    p["replied_at"] = p.get("replied_at") or self.st.now()
                    if any(w in text for w in self.r.unsub_words):
                        self.suppress(addr, "reply_unsubscribe", p["id"])
                        return {"handled": "unsubscribe", "prospect_id": p["id"]}
                    p["meeting_asked"] = any(w in text for w in self.r.meeting_words) or p.get("meeting_asked", False)
                    p["status"] = "replied"
                    self.st.event("replied", id=p["id"], meeting_asked=p["meeting_asked"])
                    return {"handled": "reply", "prospect_id": p["id"], "meeting_asked": p["meeting_asked"]}
            return {"handled": "unknown_sender"}
        if t == "email.delivered":
            return {"handled": t}
        return {"handled": "ignored"}

    # --- digest and report
    def report(self, since=None):
        now = self.st.now()
        since = since if since is not None else now - DAY
        ps = list(self.s["prospects"].values())
        ds = list(self.s["drafts"].values())
        in_window = lambda t: t and since <= t <= now
        return {
            "window": {"from": iso(since), "to": iso(now)},
            "prospects_total": len(ps), "prospects_new": sum(1 for p in ps if in_window(p["created_at"])),
            "sent": sum(1 for d in ds if in_window(d.get("sent_at"))),
            "sent_total": sum(1 for d in ds if d.get("sent_at")),
            "followups_total": sum(1 for d in ds if d.get("sent_at") and d["kind"] == "followup"),
            "replies_total": sum(1 for p in ps if p.get("replied_at")),
            "meetings_asked_total": sum(1 for p in ps if p.get("meeting_asked")),
            "unsubscribed_total": sum(1 for p in ps if p.get("suppressed_at")),
            "drafts_waiting": sum(1 for d in ds if d.get("status") in ("pending", "approved") and d["kind"] == "first"),
            "waiting_for_approval": [d["id"] for d in ds if d.get("status") == "pending"],
            "cap": {"sent_today": self.sent_today(), "cap": self.r.daily_send_cap},
            "lanes": {"goals": [p["name"] for p in ps if p["status"] in ("new", "researched", "drafted")],
                      "done": [{"prospect": self.s["prospects"][d["prospect_id"]]["name"], "kind": d["kind"],
                                "resend_id": d["resend_id"], "sent_at": iso(d["sent_at"])} for d in ds if d.get("sent_at")]},
        }

    def digest(self, volary):
        rep = self.report()
        # The volary's digest (docs: runtime/digest.md): spend.volary.spent_usd for today,
        # spend.month_total_usd, approvals.pending.
        sp = volary.get("spend") or {}
        usd = (sp.get("volary") or {}).get("spent_usd")
        month = sp.get("month_total_usd")
        n_pending = (volary.get("approvals") or {}).get("pending", "n/a")
        lines = [
            "VOLENT sales engine, daily digest (%s to %s UTC)" % (rep["window"]["from"], rep["window"]["to"]),
            "",
            "Sent: %d in the last 24 h (%d in total, %d follow-ups)" % (rep["sent"], rep["sent_total"], rep["followups_total"]),
            "Replies: %d   Meetings asked: %d   Unsubscribed: %d" % (rep["replies_total"], rep["meetings_asked_total"], rep["unsubscribed_total"]),
            "New prospects: %d (%d in the CRM)   Drafts waiting: %d" % (rep["prospects_new"], rep["prospects_total"], rep["drafts_waiting"]),
            "Waiting for your approval on the volary: %s" % n_pending,
            "Model spend (the volary's ledger): $%s today, $%s this month" % (usd if usd is not None else "n/a", month if month is not None else "n/a"),
        ]
        pend = [d for d in sorted(self.s["drafts"].values(), key=lambda d: d["created_at"]) if d.get("status") == "pending"]
        if pend:
            lines += ["", "Waiting for your approval in the desk (%d). Each link opens one email; nothing is sent until you press Approve:" % len(pend)]
            for d in pend[:25]:
                lines.append("  %s to %s: %s\n  %s" % (d["kind"], d["email"]["to"][0], d["subject"], self.review_link(d)))
        body = "\n".join(lines)
        rec = {"at": iso(self.st.now()), "report": rep, "volary_spend_usd": usd, "pending_approvals": n_pending, "text": body}
        self.s["digests"].append(rec)
        self.s["digests"] = self.s["digests"][-60:]
        sent = self._resend_digest("Sales digest: %d sent, %d replies, %d meetings asked" %
                                   (rep["sent"], rep["replies_total"], rep["meetings_asked_total"]), body)
        rec["email"] = sent
        return rec

    def review_link(self, d):
        exp = str(int(self.st.now() + 14 * DAY))
        return "%s/r/%s.%s.%s" % (self.r.public_url, d["id"], exp, review_mac(self.env["SALES_DESK_UNSUB_SECRET"], d["id"], d["sha256"], exp))

    def review_check(self, tok):
        try:
            did, exp, mac = tok.split(".")
        except ValueError:
            return None, "bad link"
        d = self.s["drafts"].get(did)
        if not d or not hmac.compare_digest(review_mac(self.env["SALES_DESK_UNSUB_SECRET"], did, d["sha256"], exp), mac):
            return None, "this link is not valid"
        if int(exp) < self.st.now():
            return None, "link expired; use the newest digest"
        return d, None

    def _resend_digest(self, subject, text):
        return self._resend({"from": self.r.sender["from"], "to": [self.r.digest_to], "subject": subject, "text": text},
                            "digest-" + day_of(self.st.now()))

    def _resend(self, email, idem):
        key = self.env.get("RESEND_API_KEY") or self.env.get("RESEND_DIGEST_KEY")
        if not key:
            return {"sent": False, "why": "RESEND_API_KEY not set"}
        doc = json.dumps(email).encode()
        req = urllib.request.Request(self.r.resend_base + "/emails", data=doc, method="POST", headers={
            "Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "volent-sales-desk/1",
            "Idempotency-Key": idem})
        ctx = ssl.create_default_context(cafile=self.r.resend_ca) if self.r.resend_ca else None
        try:
            with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
                return {"sent": True, "id": json.loads(r.read()).get("id")}
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"sent": False, "why": str(e)[:200]}

    def _ordered(self):
        return sorted(self.s["prospects"].values(), key=lambda p: p["created_at"])


def to_csv(store):
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=FIELDS, extrasaction="ignore")
    w.writeheader()
    for p in sorted(store.s["prospects"].values(), key=lambda p: p["created_at"]):
        row = dict(p)
        for k in ("first_sent_at", "followup_sent_at", "replied_at", "suppressed_at", "created_at"):
            row[k] = iso(row.get(k))
        w.writerow(row)
    return out.getvalue()


# ------------------------------------------------------------------ HTTP
def make_handler(desk, test_clock):
    env = desk.env

    class H(BaseHTTPRequestHandler):
        server_version = "volent-sales-desk/1"

        def log_message(self, fmt, *a):
            sys.stderr.write("%s %s\n" % (iso(time.time()), fmt % a))

        def reply(self, code, doc, ctype="application/json"):
            b = doc.encode() if isinstance(doc, str) else json.dumps(doc).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def authed(self, name):
            want = env.get(name, "")
            got = self.headers.get("Authorization", "")
            return bool(want) and hmac.compare_digest(got, "Bearer " + want)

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

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                return self.reply(200, {"service": "volent-sales-desk"})
            if path.startswith("/u/"):
                return self.unsubscribe(path[3:])
            if path.startswith("/r/"):
                return self.review(path[3:], None)
            if path == "/api/report":
                if not self.authed("SALES_DESK_ADMIN_TOKEN"):
                    return self.reply(401, {"error": "unauthorized"})
                with LOCK:
                    rep = desk.report(since=0)
                    rep["prospects"] = list(desk.s["prospects"].values())
                    rep["drafts"] = list(desk.s["drafts"].values())
                    rep["digests"] = desk.s["digests"]
                    rep["suppressed_count"] = len(desk.s["suppressed"])
                return self.reply(200, rep)
            if path == "/api/export.csv":
                if not self.authed("SALES_DESK_ADMIN_TOKEN"):
                    return self.reply(401, {"error": "unauthorized"})
                with LOCK:
                    return self.reply(200, to_csv(desk.st), "text/csv; charset=utf-8")
            return self.reply(404, {"error": "not_found"})

        def unsubscribe(self, token):
            pid = unsub_check(env["SALES_DESK_UNSUB_SECRET"], urllib.parse.unquote(token))
            if not pid:
                return self.reply(403, "<p>This unsubscribe link is not valid.</p>", "text/html; charset=utf-8")
            with LOCK:
                p = desk.s["prospects"].get(pid)
                desk.suppress(p["contact_email"] if p else "", "unsubscribe_link", pid)
                desk.st.save()
            return self.reply(200, "<p>Done. You will get no more email from us.</p>", "text/html; charset=utf-8")

        def review(self, tok, form):
            with LOCK:
                d, why = desk.review_check(urllib.parse.unquote(tok))
                if not d:
                    return self.reply(403, "<p>%s</p>" % html.escape(why), "text/html; charset=utf-8")
                if form is not None:
                    code, out = desk.decide(d["id"], form.get("decision", [""])[0], form.get("sha256", [""])[0], "review_link")
                    desk.st.save()
                    return self.reply(code, "<p>%s</p>" % html.escape(
                        {"approved": "Approved. The sender sends it on its next run.", "rejected": "Rejected. It will not be sent."}.get(
                            out.get("status"), json.dumps(out))), "text/html; charset=utf-8")
                e = d["email"]
                page = "<p>%s, status <b>%s</b></p><p>To: %s<br>Subject: %s</p><pre style=\"white-space:pre-wrap\">%s</pre>" % (
                    html.escape(d["kind"]), html.escape(d.get("status", "")), html.escape(e["to"][0]), html.escape(e["subject"]), html.escape(e["text"]))
                if d.get("status") == "pending":
                    page += ('<form method="post"><input type="hidden" name="sha256" value="%s"><button name="decision" value="approved">Approve</button> '
                             '<button name="decision" value="rejected">Reject</button></form>' % d["sha256"])
                return self.reply(200, page, "text/html; charset=utf-8")

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            try:
                raw = self.body()
            except ValueError:
                return self.reply(413, {"error": "too_large"})
            if path.startswith("/r/"):
                return self.review(path[3:], urllib.parse.parse_qs(raw.decode(errors="replace")))
            if path.startswith("/api/admin/drafts/") and path.endswith("/decide"):
                if not self.authed("SALES_DESK_ADMIN_TOKEN"):
                    return self.reply(401, {"error": "unauthorized"})
                try:
                    a = json.loads(raw or b"{}")
                except ValueError:
                    return self.reply(400, {"error": "bad_json"})
                with LOCK:
                    code, out = desk.decide(path.split("/")[4], a.get("decision"), a.get("sha256"), "admin_api")
                    desk.st.save()
                return self.reply(code, out)
            if path.startswith("/u/"):                      # RFC 8058 one-click unsubscribe
                return self.unsubscribe(path[3:])
            if path == "/hooks/resend":
                wid, why = verify_svix(env.get("RESEND_WEBHOOK_SECRET", ""), {k.lower(): v for k, v in self.headers.items()}, raw)
                if not wid:
                    return self.reply(401, {"error": "webhook_refused", "detail": why})
                with LOCK:
                    if wid in desk.s["webhook_ids"]:
                        return self.reply(200, {"duplicate": True})
                    try:
                        out = desk.resend_event(json.loads(raw))
                    except ValueError:
                        return self.reply(400, {"error": "bad_json"})
                    desk.s["webhook_ids"][wid] = time.time()
                    desk.st.save()
                return self.reply(200, out)
            if path == "/api/digest":
                if not self.authed("SALES_DESK_DIGEST_TOKEN"):
                    return self.reply(401, {"error": "unauthorized"})
                with LOCK:
                    try:
                        rec = desk.digest(json.loads(raw or b"{}"))
                    except ValueError:
                        return self.reply(400, {"error": "bad_json"})
                    desk.st.save()
                return self.reply(200, {"received": True, "email": rec["email"]})
            if path == "/test/clock" and test_clock:
                if not self.authed("SALES_DESK_ADMIN_TOKEN"):
                    return self.reply(401, {"error": "unauthorized"})
                with LOCK:
                    desk.s["clock_offset"] += int(json.loads(raw)["advance_days"]) * DAY
                    desk.st.save()
                return self.reply(200, {"now": iso(desk.st.now())})
            if not path.startswith("/api/"):
                return self.reply(404, {"error": "not_found"})
            if not self.authed("SALES_DESK_AGENT_TOKEN"):
                return self.reply(401, {"error": "unauthorized"})
            try:
                a = json.loads(raw or b"{}")
            except ValueError:
                return self.reply(400, {"error": "bad_json"})
            routes = {"/api/prospects": lambda: desk.add_prospect(a), "/api/research/next": desk.next_research,
                      "/api/research/note": lambda: desk.save_note(a), "/api/write/next": desk.next_write,
                      "/api/write/draft": lambda: desk.save_draft(a), "/api/send/next": desk.next_send,
                      "/api/send/dispatch": lambda: desk.dispatch(a), "/api/followup/next": desk.next_followup}
            fn = routes.get(path)
            if not fn:
                return self.reply(404, {"error": "not_found"})
            with LOCK:
                code, doc = fn()
                desk.st.save()
            return self.reply(code, doc)

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["serve", "export"])
    ap.add_argument("--data", required=True)
    ap.add_argument("--config")
    ap.add_argument("--port", type=int, default=4091)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--test-clock", action="store_true", help="test only: allow POST /test/clock")
    A = ap.parse_args()
    store = Store(A.data)
    if A.cmd == "export":
        sys.stdout.write(to_csv(store))
        return
    env = {k: os.environ.get(k, "") for k in ("SALES_DESK_AGENT_TOKEN", "SALES_DESK_DIGEST_TOKEN", "SALES_DESK_ADMIN_TOKEN",
                                              "SALES_DESK_UNSUB_SECRET", "RESEND_WEBHOOK_SECRET", "RESEND_API_KEY", "RESEND_DIGEST_KEY")}
    for k in ("SALES_DESK_AGENT_TOKEN", "SALES_DESK_DIGEST_TOKEN", "SALES_DESK_ADMIN_TOKEN", "SALES_DESK_UNSUB_SECRET", "RESEND_WEBHOOK_SECRET"):
        if len(env[k]) < 16:
            sys.exit("sales_desk: %s must be set (at least 16 characters)" % k)
    desk = Desk(store, Rules(A.config), env)
    srv = ThreadingHTTPServer((A.bind, A.port), make_handler(desk, A.test_clock))
    sys.stderr.write("sales desk on http://%s:%d, data %s\n" % (A.bind, A.port, A.data))
    srv.serve_forever()


if __name__ == "__main__":
    main()
