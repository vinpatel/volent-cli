#!/usr/bin/env python3
"""Unit tests for the fleet desk's rules, no volary needed. Synthetic data only.

    python3 -I tests/test_desk.py
"""
import hashlib
import hmac
import functools
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "desk"))
import fleet_desk as fd  # noqa: E402

ROOT = os.path.join(HERE, "..")


def make_desk(postal="VOLENT (test), 1 Example Street, Testville, TS 00000", cap=2):
    d = tempfile.mkdtemp(prefix="fleet-desk-test-")
    conf = json.load(open(os.path.join(ROOT, "desk.example.json")))
    conf["products"] = {k: os.path.join(ROOT, v) for k, v in conf["products"].items()}
    conf.update(digest_to="vin@digest.example", count_test_mode=True, public_url="https://desk.test")
    conf["product_overrides"] = {p: {"prospecting": {"source_hosts": ["directory.test"], "segments": ["agency", "small_business", "saas", "founder", "privacy_publisher"], "per_day": 10},
                                     "caps": {"outreach_per_day": cap, "customer_per_day": 50},
                                     "stripe": {"product_ids": ["prod_sim_" + p]},
                                     "sender": {"postal_address": postal}} for p in conf["products"]}
    path = os.path.join(d, "desk.json")
    json.dump(conf, open(path, "w"))
    env = {"FLEET_DESK_LINK_SECRET": "link-secret-for-tests-0123456789", "FLEET_DESK_RESEND_KEY": "re_test",
           "FLEET_OPTOUTLY_STRIPE_WEBHOOK_SECRET": "whsec_stripe_test_secret"}
    clock = fd.Clock(d, True)
    desk = fd.Desk(d, path, env, clock)
    desk.sent = []
    desk.resend = lambda e, idem, tags=None: (desk.sent.append((e, idem)), {"sent": True, "id": "re_%d" % len(desk.sent)})[1]
    desk.fetch_source = lambda url: "<a href='mailto:hello@a.example'>hello@a.example</a> hello@b.example hello@c.example"
    return desk


def prospect(p, n):
    code, out = p.add_prospect({"name": "Co %s" % n, "website": "https://%s.example/" % n, "contact_email": "hello@%s.example" % n,
                                "source_url": "https://directory.test/partner/%s/" % n, "segment": "agency"})
    assert code == 201, out
    return out["prospect_id"]


def draft_first(p, pid):
    code, out = p.save_draft({"kind": "first", "prospect_id": pid, "subject": "A question", "body": "Hi team, would a short call be useful?\n\nVin"})
    assert code == 201, out
    return out["item_id"]


def approve(p, iid):
    return p.decide(iid, "approved", p.s["items"][iid]["sha256"], "test")


# aeorank-cli JSON (the fields the desk reads), as a scan of a synthetic site would print it.
CLI_DOC = {"url": "https://ledgerly.example/", "score": 41, "grade": "D", "pagesScanned": 3, "dimensions": [
    {"id": "llms-txt", "name": "llms.txt Presence", "score": 0, "maxScore": 10, "weight": "high", "status": "fail"},
    {"id": "schema-markup", "name": "Schema.org Markup", "score": 2, "maxScore": 10, "weight": "high", "status": "fail"},
    {"id": "faq-speakable", "name": "FAQ & Speakable", "score": 0, "maxScore": 10, "weight": "low", "status": "fail"},
    {"id": "robots-txt", "name": "Robots.txt for AI", "score": 3, "maxScore": 10, "weight": "medium", "status": "fail"},
    {"id": "https-redirects", "name": "HTTPS & Redirects", "score": 10, "maxScore": 10, "weight": "low", "status": "pass"}]}
SOURCE_PAGE = "<p>Website: <a href='https://ledgerly.example/'>ledgerly.example</a></p><a href='mailto:team@ledgerly.example'>team@ledgerly.example</a>"
SITE = os.path.join(HERE, "prospect-site")


def scan_desk(doc=None, home_status=200, version="0.1.2"):
    """An AEOrank desk whose scanner returns `doc` (None: the scanner is not installed, the real failure path)."""
    desk = make_desk()
    desk.fetch_source = lambda url: SOURCE_PAGE
    if doc is not None:
        def run(prod, p):
            url, hosts = desk.scan_target(p)
            return desk.scan_result(doc, [("served", "GET", url.rstrip("/"), home_status)], url, version, desk.clock.now())
        desk.run_prospect_scan = run
    p = desk.products["aeorank"]
    code, out = p.add_prospect({"name": "Ledgerly", "website": "https://ledgerly.example/", "contact_email": "team@ledgerly.example",
                                "source_url": "https://directory.test/partner/ledgerly/", "segment": "saas"})
    assert code == 201, out
    p.prepare_write(threading.Lock())
    return desk, p, out["prospect_id"]


def first(p, pid, body, subject="A question about Ledgerly"):
    return p.save_draft({"kind": "first", "prospect_id": pid, "subject": subject, "body": body})


class FixtureSite:
    """The synthetic prospect site on 127.0.0.1, plus /go-away (redirect to another host) and /same (same-host redirect)."""

    def __enter__(self):
        class H(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/go-away":
                    self.send_response(302)
                    self.send_header("Location", "https://elsewhere.example/")
                    self.end_headers()
                    return
                if self.path == "/same":
                    self.send_response(301)
                    self.send_header("Location", "/about/")
                    self.end_headers()
                    return
                super().do_GET()

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=SITE))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.local = "http://127.0.0.1:%d" % self.srv.server_address[1]
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


class DeskTests(unittest.TestCase):
    def test_postal_placeholder_blocks_drafts_not_posts(self):
        desk = make_desk(postal="POSTAL_ADDRESS_TODO")
        p = desk.products["optoutly"]
        pid = prospect(p, "a")
        code, out = p.save_draft({"kind": "first", "prospect_id": pid, "subject": "Hi", "body": "Hello"})
        self.assertEqual((code, out["error"]), (503, "postal_address_not_set"))
        code, _ = p.save_post({"channel": "x", "title": "t", "text": "A plain note."})
        self.assertEqual(code, 201)

    def test_approval_persists_for_days_and_gates_send(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        iid = draft_first(p, prospect(p, "a"))
        self.assertEqual(p.next_send()[1].get("done"), True)
        code, out = p.dispatch({"item_id": iid})
        self.assertEqual((code, out["error"]), (409, "not_approved"))
        self.assertEqual(desk.sent, [])
        desk.clock.advance(3)                       # Vin approves three days later
        self.assertEqual(approve(p, iid)[0], 200)
        nxt = p.next_send()[1]
        self.assertEqual(nxt["item_id"], iid)
        code, out = p.dispatch({"item_id": iid})
        self.assertEqual(code, 200)
        self.assertEqual(len(desk.sent), 1)
        self.assertEqual(fd.email_sha(desk.sent[0][0]), p.s["items"][iid]["decided_sha256"])
        self.assertEqual(p.dispatch({"item_id": iid})[1].get("already"), True)
        self.assertEqual(len(desk.sent), 1)

    def test_sha_binding(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        iid = draft_first(p, prospect(p, "a"))
        self.assertEqual(p.decide(iid, "approved", "0" * 64, "test")[1]["error"], "sha256_mismatch")
        approve(p, iid)
        p.s["items"][iid]["email"]["text"] += " (changed after approval)"
        self.assertEqual(p.dispatch({"item_id": iid})[1]["error"], "changed_after_approval")
        self.assertEqual(desk.sent, [])

    def test_cap_and_next_day(self):
        desk = make_desk(cap=2)
        p = desk.products["aeorank"]
        ids = [draft_first(p, prospect(p, n)) for n in "abc"]
        for i in ids:
            approve(p, i)
        sent = 0
        while True:
            n = p.next_send()[1]
            if n.get("done"):
                break
            p.dispatch({"item_id": n["item_id"]})
            sent += 1
        self.assertEqual(sent, 2)
        self.assertIn("outreach_cap", p.next_send()[1]["reason"])
        desk.clock.advance(1)
        n = p.next_send()[1]
        self.assertEqual(n["item_id"], ids[2])

    def test_unsubscribe_drops_approved_email(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        pid = prospect(p, "a")
        iid = draft_first(p, pid)
        approve(p, iid)
        p.suppress("hello@a.example", "unsubscribe_link", "p." + pid)
        self.assertTrue(p.next_send()[1]["done"])
        self.assertEqual(p.s["items"][iid]["status"], "dropped")
        self.assertEqual(desk.sent, [])

    def test_unsubscribe_link_signature(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        link = p.link("unsub", "p.p_1234")
        tok = link.rsplit("/", 1)[1]
        self.assertEqual(p.link_ref("unsub", tok), "p.p_1234")
        self.assertIsNone(p.link_ref("unsub", tok[:-2] + "xx"))
        self.assertIsNone(desk.products["aeorank"].link_ref("unsub", tok))      # not valid for another product

    def test_followup_timing_and_once(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        a, b = prospect(p, "a"), prospect(p, "b")
        for pid in (a, b):
            i = draft_first(p, pid)
            approve(p, i)
            p.dispatch({"item_id": i})
        desk.clock.advance(3)
        self.assertTrue(p.next_followup()[1]["done"])
        p.resend_event({"type": "email.received", "data": {"from": "hello@b.example", "to": ["vin@outreach.volent.dev"], "subject": "Re", "text": "Can we book a call?"}})
        self.assertTrue(p.s["prospects"][b]["meeting_asked"])
        desk.clock.advance(1)
        n = p.next_followup()[1]
        self.assertEqual(n["prospect_id"], a)
        code, out = p.save_draft({"kind": "followup", "prospect_id": a, "subject": "x", "body": "Checking in. Is a call useful?"})
        self.assertEqual(code, 201)
        self.assertTrue(p.next_followup()[1]["done"])                 # never twice
        approve(p, out["item_id"])
        self.assertEqual(p.dispatch({"item_id": out["item_id"]})[0], 200)
        self.assertTrue(p.s["items"][out["item_id"]]["subject"].startswith("Re: "))
        self.assertEqual(p.save_draft({"kind": "followup", "prospect_id": a, "subject": "x", "body": "Again?"})[0], 409)

    def test_support_escalation_and_redaction(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        t1 = p.add_ticket("Sam <sam@cust.example>", "Question", "How do I see my listings? Call me at +1 555 010 9999 or sam@cust.example", "email")
        t2 = p.add_ticket("Pat <pat@cust.example>", "Refund", "I want a refund or I will dispute the charge.", "email")
        self.assertEqual(t2["status"], "escalated")
        self.assertIn("refund", t2["escalation_reasons"])
        n = p.next_ticket()[1]
        self.assertEqual(n["ticket_id"], t1["id"])
        self.assertNotIn("sam@cust.example", json.dumps(n))
        self.assertNotIn("555 010", json.dumps(n))
        self.assertEqual(p.save_reply({"ticket_id": t2["id"], "body": "Sure"})[1]["error"], "must_escalate")
        self.assertEqual(p.save_reply({"ticket_id": t1["id"], "body": "We can give you a refund."})[1]["error"], "must_escalate")
        self.assertEqual(p.save_reply({"ticket_id": t1["id"], "body": "The dashboard lists every listing."})[0], 201)
        self.assertEqual(len(desk.sent), 1)                       # only the escalation alert, to Vin
        self.assertEqual(desk.sent[0][0]["to"], ["vin@digest.example"])

    def stripe(self, p, ev):
        body = json.dumps(ev).encode()
        t = int(time.time())
        sig = hmac.new(b"whsec_stripe_test_secret", b"%d." % t + body, hashlib.sha256).hexdigest()
        ok, _ = fd.verify_stripe(p.secret("STRIPE_WEBHOOK_SECRET"), "t=%d,v1=%s" % (t, sig), body)
        self.assertTrue(ok)
        self.assertFalse(fd.verify_stripe(p.secret("STRIPE_WEBHOOK_SECRET"), "t=%d,v1=%s" % (t, "0" * 64), body)[0])
        return p.stripe_event(ev)

    def test_customer_lifecycle_numbers_and_privacy(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        end = int(desk.clock.now() + 20 * 86400)
        out = self.stripe(p, {"id": "evt_1", "type": "invoice.paid", "livemode": False, "data": {"object": {
            "customer": "cus_sim1", "customer_email": "sim.one@customer.example", "customer_name": "Sim One", "amount_paid": 6900, "currency": "usd",
            "lines": {"data": [{"period": {"end": end}, "price": {"product": "prod_sim_optoutly", "unit_amount": 6900, "nickname": "Individual", "recurring": {"interval": "year"}}}]}}}})
        cref = out["customer_ref"]
        n = p.next_onboarding()[1]
        self.assertEqual(n["step"], "welcome")
        self.assertNotIn("sim.one@customer.example", json.dumps(n))
        self.assertEqual(n["greeting"], "Hi")                     # Optoutly shares no first name
        code, d = p.save_draft({"kind": "onboarding", "customer_ref": cref, "step": "welcome", "subject": "Welcome", "body": "Hi, welcome."})
        self.assertEqual(code, 201)
        self.assertNotIn("sim.one", json.dumps(p.next_send()))
        r = p.next_report()[1]
        self.assertEqual(r["kind"], "renewal")
        self.assertIn("$69.00", r["facts_line"])
        bad = p.save_draft({"kind": "renewal", "customer_ref": cref, "subject": "Renewal", "body": "Renews soon at $79."})
        self.assertEqual(bad[0], 422)
        good = p.save_draft({"kind": "renewal", "customer_ref": cref, "subject": "Renewal", "body": r["facts_line"]})
        self.assertEqual(good[0], 201, good)
        sb = desk.scoreboard()
        self.assertEqual(sb["products"]["optoutly"]["paying_customers"], 1)
        self.assertEqual(sb["products"]["optoutly"]["revenue_usd"], 69.0)
        desk.c["count_test_mode"] = False
        self.assertEqual(desk.scoreboard()["products"]["optoutly"]["paying_customers"], 0)   # test-mode money is not revenue

    def test_review_link(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        iid = draft_first(p, prospect(p, "a"))
        tok = p.review_link(p.s["items"][iid]).rsplit("/", 1)[1]
        it, why = p.review_check(tok)
        self.assertEqual(it["id"], iid)
        self.assertIsNone(p.review_check(tok[:-3] + "AAA")[0])
        desk.clock.advance(15)
        self.assertEqual(p.review_check(tok)[1], "link expired; use the newest digest")

    def test_aeorank_shipped_config_fails_closed(self):
        # products/aeorank.json exactly as committed (no test overrides): no
        # vetted public source yet, postal address still the placeholder.
        d = tempfile.mkdtemp(prefix="fleet-desk-prod-")
        conf = json.load(open(os.path.join(ROOT, "desk.example.json")))
        conf["products"] = {k: os.path.join(ROOT, v) for k, v in conf["products"].items()}
        path = os.path.join(d, "desk.json")
        json.dump(conf, open(path, "w"))
        desk = fd.Desk(d, path, {"FLEET_DESK_LINK_SECRET": "link-secret-for-tests-0123456789"}, fd.Clock(d, True))
        sent = []
        desk.resend = lambda e, idem, tags=None: (sent.append(e), {"sent": True, "id": "re_x"})[1]
        desk.fetch_source = lambda url: "hello@a.example"
        p = desk.products["aeorank"]
        self.assertEqual(p.c["prospecting"]["source_hosts"], [])
        self.assertEqual(p.c["sender"]["postal_address"], fd.PLACEHOLDER_POSTAL)
        self.assertFalse(desk.c.get("count_test_mode"))
        code, out = p.add_prospect({"name": "A", "website": "https://a.example/", "contact_email": "hello@a.example",
                                    "source_url": "https://directory.test/partner/a/", "segment": "agency"})
        self.assertEqual((code, out["error"]), (422, "source_not_allowed"))
        self.assertEqual(p.s["prospects"], {})
        code, out = p.save_draft({"kind": "first", "prospect_id": "p_none", "subject": "Hi", "body": "Hello"})
        self.assertEqual(code, 503)
        self.assertEqual(out["error"], "postal_address_not_set")
        self.assertEqual(sent, [])
        for phrase in ("the best", "better than", "fully autonomous", "guarantee"):
            self.assertIn(phrase, p.banned())

    def test_aeorank_guessed_email_refused(self):
        desk = make_desk()
        p = desk.products["aeorank"]
        base = {"name": "X", "website": "https://x.example/", "source_url": "https://directory.test/partner/x/", "segment": "saas"}
        self.assertEqual(p.add_prospect(dict(base, contact_email="info@x.example"))[1]["error"], "email_not_on_source")
        self.assertEqual(p.add_prospect(dict(base, contact_email="hello@a.example"))[0], 201)

    def test_guessed_partial_and_echoed_emails_refused(self):
        desk = make_desk()
        p = desk.products["optoutly"]
        base = {"name": "X", "website": "https://x.example/", "source_url": "https://directory.test/partner/x/", "segment": "agency"}
        self.assertEqual(p.add_prospect(dict(base, contact_email="llo@a.example"))[1]["error"], "email_not_on_source")   # part of hello@a.example
        self.assertEqual(p.add_prospect(dict(base, contact_email="hello@a.exam"))[1]["error"], "email_not_on_source")
        self.assertEqual(p.add_prospect(dict(base, contact_email="a@x.example, hello@a.example"))[1]["error"], "bad_email")
        echo = dict(base, contact_email="guess@x.example", source_url="https://directory.test/partner/x/?q=guess@x.example")
        self.assertEqual(p.add_prospect(echo)[1]["error"], "source_not_allowed")
        path = dict(base, contact_email="guess@x.example", source_url="https://directory.test/partner/guess@x.example/")
        self.assertEqual(p.add_prospect(path)[1]["error"], "source_not_allowed")
        self.assertEqual(p.add_prospect(dict(base, contact_email="hello@a.example"))[0], 201)

    def test_unsubscribe_covers_every_products_outreach(self):
        desk = make_desk()
        o, a = desk.products["optoutly"], desk.products["aeorank"]
        pid_a = prospect(a, "a")
        pid_o = prospect(o, "b")
        io = draft_first(o, pid_o)
        approve(o, io)
        # unsubscribe from AEOrank outreach (same sender address) also stops Optoutly outreach
        a.suppress("hello@a.example", "unsubscribe_link", "p." + pid_a)
        self.assertEqual(o.add_prospect({"name": "Co a2", "website": "https://a2.example/", "contact_email": "hello@a.example",
                                         "source_url": "https://directory.test/partner/a2/", "segment": "agency"})[1].get("suppressed"), True)
        # mail to the List-Unsubscribe mailto is an opt-out whatever it says, and never a support ticket
        out = a.resend_event({"type": "email.received", "data": {"from": "hello@b.example", "to": ["unsubscribe@outreach.volent.dev"], "subject": "", "text": ""}})
        self.assertEqual(out["handled"], "unsubscribe")
        self.assertEqual(o.s["items"][io]["status"], "approved")
        self.assertTrue(o.next_send()[1]["done"])
        self.assertEqual(o.s["items"][io]["status"], "dropped")
        self.assertEqual(desk.sent, [])
        self.assertEqual(a.s["tickets"], {})

    def test_reply_matched_in_the_product_that_wrote(self):
        desk = make_desk()
        o, a = desk.products["optoutly"], desk.products["aeorank"]
        pid = prospect(o, "c")
        i = draft_first(o, pid)
        approve(o, i)
        o.dispatch({"item_id": i})
        out = a.resend_event({"type": "email.received", "data": {"from": "hello@c.example", "to": ["vin@outreach.volent.dev"], "subject": "Re", "text": "Thanks, maybe later"}})
        self.assertEqual((out["handled"], out.get("product")), ("reply", "optoutly"))
        self.assertTrue(o.s["prospects"][pid]["replied_at"])
        desk.clock.advance(5)
        self.assertTrue(o.next_followup()[1]["done"])            # no follow-up after a reply, wherever it arrived

    def test_inbound_for_another_product_is_not_a_ticket(self):
        desk = make_desk()
        o, a = desk.products["optoutly"], desk.products["aeorank"]
        ev = {"type": "email.received", "data": {"from": "pat@cust.example", "to": ["support@optoutly.com"], "subject": "Help", "text": "Where is my dashboard?"}}
        self.assertEqual(a.resend_event(ev)["handled"], "ignored")      # account-wide webhook: AEOrank's hook sees it too
        self.assertEqual(a.s["tickets"], {})
        self.assertEqual(o.resend_event(ev)["handled"], "ticket")
        stray = {"type": "email.received", "data": {"from": "x@stranger.example", "to": ["vin@outreach.volent.dev"], "subject": "Hi", "text": "hello"}}
        self.assertEqual(o.resend_event(stray)["handled"], "ignored")

    def test_shared_stripe_account(self):
        desk = make_desk()
        o, a = desk.products["optoutly"], desk.products["aeorank"]
        ev = {"id": "evt_s", "type": "invoice.paid", "livemode": False, "data": {"object": {"customer": "cus_s", "customer_email": "s@customer.example",
              "amount_paid": 2900, "lines": {"data": [{"price": {"product": "prod_sim_aeorank", "unit_amount": 2900, "recurring": {"interval": "month"}}}]}}}}
        self.assertEqual(o.stripe_event(ev)["handled"], "ignored")
        self.assertEqual(o.s["customers"], {})
        self.assertEqual(a.stripe_event(ev)["handled"], "invoice.paid")
        bare = {"id": "evt_b", "type": "checkout.session.completed", "livemode": False, "data": {"object": {"customer": "cus_b", "mode": "payment",
                "payment_status": "paid", "amount_total": 100, "customer_details": {"email": "b@customer.example"}}}}
        self.assertEqual(o.stripe_event(bare)["handled"], "ignored")    # names no product: not adopted
        self.assertEqual(o.s["customers"], {})

    def test_lint(self):
        desk = make_desk()
        p = desk.products["aeorank"]
        probs = p.lint("We are better than the rest", "Fully autonomous agents, 73% cheaper. Mail me at a@b.example", "first")
        self.assertGreaterEqual(len(probs), 4)
        self.assertEqual(p.lint("Hello", "AEOrank checks 36 signals that answer engines use.", "first"), [])

    # --- AEOrank: the desk scans the prospect's site; a draft quotes only what the scan recorded
    def test_scan_score_quoted_exactly(self):
        desk, p, pid = scan_desk(CLI_DOC)
        sc = p.s["prospects"][pid]["scan"]
        self.assertEqual((sc["status"], sc["score"], sc["tool"], sc["tool_version"]), ("ok", 41, "aeorank-cli", "0.1.2"))
        self.assertTrue(sc["scanned_at"].endswith("Z"))
        self.assertEqual([c["name"] for c in sc["failing_checks"]], ["llms.txt Presence", "FAQ & Speakable", "Schema.org Markup"])
        for f in sc["facts"]:
            self.assertIn("aeorank-cli 0.1.2", f["measured"])
            self.assertIn(sc["scanned_at"], f["measured"])
        w = p.next_write()[1]
        self.assertEqual(w["prospect_id"], pid)
        self.assertEqual(w["prospect_facts"], ["Your site scored 41/100 in an AEOrank scan",
                                               "Failing AEOrank check on your site: llms.txt Presence",
                                               "Failing AEOrank check on your site: FAQ & Speakable",
                                               "Failing AEOrank check on your site: Schema.org Markup"])
        self.assertTrue(w["score_line"].startswith("allowed"))
        for wrong in ("Your site scored 42/100 in an AEOrank scan.", "Your site scored 40 in an AEOrank scan.",
                      "Your AEOrank score is 14 out of 100.",
                      "Your site scored 36/100 in an AEOrank scan."):   # 36 and 100 are facts; 36 is not the score
            code, out = first(p, pid, "Hi team, " + wrong + " Would a short call be useful?")
            self.assertEqual((code, out["error"]), (422, "draft_refused"), wrong)
        body = ("Hi team, I read about your help center. Your site scored 41/100 in an AEOrank scan. "
                "Failing AEOrank check on your site: llms.txt Presence. Would a short call be useful?")
        code, out = first(p, pid, body)
        self.assertEqual(code, 201, out)
        self.assertIn("Your site scored 41/100 in an AEOrank scan", p.s["items"][out["item_id"]]["email"]["text"])
        self.assertEqual(desk.sent, [])                         # drafting sends nothing; Vin approves each email

    def test_scan_failed_no_score_line(self):
        for doc, home in ((None, 200), (CLI_DOC, 404), (dict(CLI_DOC, score=None), 200), ({"error": "fetch failed"}, 200)):
            desk, p, pid = scan_desk(doc, home)
            sc = p.s["prospects"][pid]["scan"]
            self.assertEqual(sc["status"], "failed", (doc, home))
            self.assertNotIn("score", sc)
            self.assertNotIn("facts", sc)
            w = p.next_write()[1]
            self.assertEqual(w["prospect_facts"], [])
            self.assertTrue(w["score_line"].startswith("none"))
            for estimate in ("Your site scored 41/100 in an AEOrank scan.", "Your site likely scores around 40.",
                             "Your AEOrank score looks low.", "We think your site scored badly."):
                code, out = first(p, pid, "Hi team, " + estimate + " Would a short call be useful?")
                self.assertEqual((code, out["error"]), (422, "draft_refused"), estimate)
            code, out = first(p, pid, "Hi team, AEOrank checks 36 signals that answer engines use. Would a short call be useful?")
            self.assertEqual(code, 201, out)
        # a failed scan is recorded once and not retried into a guess
        self.assertIsNone(p.scan_job())

    def test_draft_numbers_only_from_facts(self):
        desk, p, pid = scan_desk(CLI_DOC)
        sc = p.s["prospects"][pid]["scan"]
        for extra in ("We read 3 pages of your site.",           # pages scanned: recorded, not a quotable fact
                      "Llms.txt Presence got 0 of 10.",          # a check's points: not a fact
                      "The scan ran in %s." % sc["scanned_at"][:4],
                      "Most sites gain 20 points.", "It takes 5 minutes."):
            code, out = first(p, pid, "Hi team, your site scored 41/100 in an AEOrank scan. " + extra + " Would a short call be useful?")
            self.assertEqual((code, out["error"]), (422, "draft_refused"), extra)
            self.assertTrue(any("number" in x or "score" in x for x in out["problems"]), out)
        code, out = first(p, pid, "Hi team, your site scored 41/100 in an AEOrank scan. AEOrank checks 36 signals that answer engines use. Would a short call be useful?")
        self.assertEqual(code, 201, out)
        # another prospect's score is not this prospect's fact
        desk.fetch_source = lambda url: "<a href='https://orchard.example/'>x</a> hello@orchard.example"
        code, o2 = p.add_prospect({"name": "Orchard", "website": "https://orchard.example/", "contact_email": "hello@orchard.example",
                                   "source_url": "https://directory.test/partner/orchard/", "segment": "agency"})
        self.assertEqual(code, 201)
        desk.run_prospect_scan = lambda prod, pr: {"status": "failed", "tool": "aeorank-cli", "error": "test", "scanned_at": fd.iso(desk.clock.now())}
        p.prepare_write(threading.Lock())
        code, out = first(p, o2["prospect_id"], "Hi team, your site scored 41/100 in an AEOrank scan. Would a short call be useful?")
        self.assertEqual((code, out["error"]), (422, "draft_refused"))

    def test_scan_keeps_existing_rules(self):
        # postal placeholder still blocks every draft, scan or not; the scan never adds a prospect or sends
        desk, p, pid = scan_desk(CLI_DOC)
        p.c["sender"]["postal_address"] = fd.PLACEHOLDER_POSTAL
        code, out = first(p, pid, "Hi team, your site scored 41/100 in an AEOrank scan. Would a short call be useful?")
        self.assertEqual((code, out["error"]), (503, "postal_address_not_set"))
        self.assertEqual(desk.sent, [])
        self.assertEqual(p.next_send()[1].get("done"), True)
        # Optoutly has no prospect scan: nothing changes for it
        o = desk.products["optoutly"]
        self.assertIsNone(o.scan_conf())
        self.assertNotIn("prospect_facts", o.next_write()[1])

    def test_scan_target_is_the_site_on_the_source_page(self):
        desk = make_desk()
        p = {"website": "https://ledgerly.example/about", "source_url": "https://directory.test/partner/ledgerly/"}
        desk.fetch_source = lambda url: SOURCE_PAGE
        self.assertEqual(desk.scan_target(p), ("https://ledgerly.example/", {"ledgerly.example", "www.ledgerly.example"}))
        desk.fetch_source = lambda url: "<a href='https://other.example/'>x</a> team@ledgerly.example"
        with self.assertRaises(ValueError):                    # a model cannot point the scan at a host the source does not name
            desk.scan_target(p)
        with self.assertRaises(ValueError):
            desk.scan_target(dict(p, website="http://ledgerly.example/"))

    def test_scan_gate_rules(self):
        desk = make_desk()
        hosts = {"ledgerly.example", "www.ledgerly.example"}
        for url in ("http://ledgerly.example/", "https://elsewhere.example/", "https://ledgerly.example:8443/",
                    "https://user:pw@ledgerly.example/", "https://127.0.0.1/", "https://ledgerly.example.evil.example/"):
            self.assertIsNotNone(desk.scan_url_problem(url, hosts), url)
        self.assertFalse(desk.public_host("127.0.0.1"))
        self.assertFalse(desk.public_host("localhost"))
        self.assertIsNotNone(desk.scan_url_problem("https://ledgerly.example/", hosts))   # does not resolve: refused
        with FixtureSite() as site:
            desk.c["source_rewrite"] = {"https://ledgerly.example": site.local}
            budget, log = {"left": 20, "lock": threading.Lock()}, []
            ok = desk.scan_gate_fetch({"url": "https://ledgerly.example/", "method": "GET"}, hosts, budget, log)
            self.assertEqual(ok["status"], 200)
            self.assertIn("Ledgerly", fd.base64.b64decode(ok["body_b64"]).decode())
            same = desk.scan_gate_fetch({"url": "https://ledgerly.example/same", "method": "GET"}, hosts, budget, log)
            self.assertEqual((same["status"], same["url"]), (200, "https://ledgerly.example/about/"))
            manual = desk.scan_gate_fetch({"url": "https://ledgerly.example/same", "method": "GET", "redirect": "manual"}, hosts, budget, log)
            self.assertEqual(manual["status"], 301)
            away = desk.scan_gate_fetch({"url": "https://ledgerly.example/go-away", "method": "GET"}, hosts, budget, log)
            self.assertIn("not the prospect's own site", away["error"])
            for m in ("POST", "PUT", "DELETE", "HEAD"):
                self.assertIn("only GET", desk.scan_gate_fetch({"url": "https://ledgerly.example/", "method": m}, hosts, budget, log)["error"])
            self.assertIn("only GET", desk.scan_gate_fetch({"url": "https://ledgerly.example/", "method": "GET", "has_body": True}, hosts, budget, log)["error"])
            self.assertIn("not the prospect's own site", desk.scan_gate_fetch({"url": "https://elsewhere.example/", "method": "GET"}, hosts, budget, log)["error"])
            tiny = {"left": 1, "lock": threading.Lock()}
            desk.scan_gate_fetch({"url": "https://ledgerly.example/", "method": "GET"}, hosts, tiny, [])
            self.assertIn("budget", desk.scan_gate_fetch({"url": "https://ledgerly.example/", "method": "GET"}, hosts, tiny, [])["error"])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_gate_preload_routes_fetch_and_blocks_other_egress(self):
        # The preload the desk runs aeorank-cli with: fetch() goes to the desk's gate, raw sockets are refused.
        desk = make_desk()
        probe = os.path.join(tempfile.mkdtemp(prefix="gate-probe-"), "probe.mjs")
        open(probe, "w").write('''
import net from "node:net";
const out = {};
const r = await fetch("https://ledgerly.example/", {headers: {"User-Agent": "AEOrank/1.0"}});
out.home = [r.status, (await r.text()).includes("Ledgerly")];
for (const [k, u, init] of [["post", "https://ledgerly.example/", {method: "POST", body: "x"}],
                            ["other", "https://elsewhere.example/", {}], ["away", "https://ledgerly.example/go-away", {}]]) {
  try { await fetch(u, init); out[k] = "allowed"; } catch (e) { out[k] = String(e.message); }
}
try { net.connect(443, "93.184.216.34"); out.raw = "allowed"; } catch (e) { out.raw = String(e.message); }
console.log(JSON.stringify(out));
''')
        gate = os.path.join(ROOT, "desk", "aeorank_gate.mjs")
        with FixtureSite() as site:
            desk.c["source_rewrite"] = {"https://ledgerly.example": site.local}
            ours, theirs = socket.socketpair()
            log = []
            threading.Thread(target=desk._serve_gate, args=(ours, {"ledgerly.example"}, {"left": 20, "lock": threading.Lock()}, log), daemon=True).start()
            r = subprocess.run(["node", "--import", "file://" + gate, probe], env={"PATH": os.environ["PATH"], "FLEET_SCAN_GATE_FD": str(theirs.fileno())},
                               pass_fds=(theirs.fileno(),), capture_output=True, timeout=60)
            theirs.close()
            ours.close()
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.assertEqual(out["home"], [200, True])
        self.assertIn("only GET", out["post"])
        self.assertIn("not the prospect's own site", out["other"])
        self.assertIn("not the prospect's own site", out["away"])
        self.assertIn("through the fleet desk only", out["raw"])
        self.assertFalse(any(x[2].startswith("https://elsewhere") and x[0] in ("ok", "served") for x in log))

    @unittest.skipUnless(os.environ.get("AEORANK_CLI") and shutil.which("node"),
                         "set AEORANK_CLI to an installed aeorank-cli dist/index.js (npm install aeorank-cli)")
    def test_real_aeorank_cli_scan_through_the_gate(self):
        desk = make_desk()
        desk.fetch_source = lambda url: SOURCE_PAGE
        desk.c["prospect_scanner"] = {"node": "node", "cli": os.environ["AEORANK_CLI"]}
        with FixtureSite() as site:
            desk.c["source_rewrite"] = {"https://ledgerly.example": site.local}
            p = desk.products["aeorank"]
            code, out = p.add_prospect({"name": "Ledgerly", "website": "https://ledgerly.example/", "contact_email": "team@ledgerly.example",
                                        "source_url": "https://directory.test/partner/ledgerly/", "segment": "saas"})
            self.assertEqual(code, 201)
            p.prepare_write(threading.Lock())
        sc = p.s["prospects"][out["prospect_id"]]["scan"]
        if fd.cli_too_old(fd.Desk.cli_version(os.environ["AEORANK_CLI"])):   # e.g. npm's 0.1.1 (aeorank #33)
            self.assertEqual((sc["status"], sc["error"]), ("failed", fd.KNOWN_BUG), sc)
            self.assertNotIn("facts", sc)
            return
        self.assertEqual(sc["status"], "ok", sc)
        self.assertEqual(sc["tool_version"], fd.Desk.cli_version(os.environ["AEORANK_CLI"]))
        self.assertGreaterEqual(sc["pages"], 1)
        self.assertEqual(sc["facts"][0]["value"], "%d/100" % sc["score"])
        code, d = first(p, out["prospect_id"], "Hi team, %s. Would a short call be useful?" % sc["facts"][0]["text"])
        self.assertEqual(code, 201, d)

    # --- aeorank-cli 0.1.1 always scores Sitemap Presence 0 (aeorank #33): nothing from it is quoted
    def test_cli_with_known_scoring_bug_is_never_quoted(self):
        doc = dict(CLI_DOC, dimensions=CLI_DOC["dimensions"] + [
            {"id": "sitemap", "name": "Sitemap Presence", "score": 0, "maxScore": 10, "weight": "high", "status": "fail"}])
        for old in ("0.1.1", "0.1.0", "0.1.2-rc.1", "", "garbage"):
            desk, p, pid = scan_desk(doc, version=old)
            sc = p.s["prospects"][pid]["scan"]
            self.assertEqual((sc["status"], sc["error"]), ("failed", fd.KNOWN_BUG), old)
            self.assertNotIn("facts", sc)
            self.assertNotIn("score", sc)
            w = p.next_write()[1]
            self.assertEqual(w["prospect_facts"], [])
            self.assertTrue(w["score_line"].startswith("none"))
            for quote in ("Your site scored 41/100 in an AEOrank scan.", "Failing AEOrank check on your site: Sitemap Presence. Your score is low."):
                self.assertEqual(first(p, pid, "Hi team, " + quote + " Would a short call be useful?")[0], 422, (old, quote))
        desk, p, pid = scan_desk(doc, version="0.1.2")
        sc = p.s["prospects"][pid]["scan"]
        self.assertEqual((sc["status"], sc["tool_version"]), ("ok", "0.1.2"))
        for good in ("0.1.2", "0.1.10", "0.2.0", "1.0.0", "v0.1.3"):
            self.assertFalse(fd.cli_too_old(good), good)
        for bad in ("0.1.1", "0.0.9", "0.1.2-beta", "", None, "0.1"):
            self.assertTrue(fd.cli_too_old(bad), bad)
        # the CLI's own report must agree with its package
        desk, p, pid = scan_desk(dict(doc, version="0.1.1"), version="0.1.2")
        self.assertEqual(p.s["prospects"][pid]["scan"]["status"], "failed")

    def test_old_cli_is_refused_before_it_runs(self):
        # an installed 0.1.1 is refused up front: no scan, no request to the prospect's site,
        # and a product config cannot lower the floor
        root = tempfile.mkdtemp(prefix="old-cli-")
        os.makedirs(os.path.join(root, "dist"))
        open(os.path.join(root, "dist", "index.js"), "w").write("throw new Error('must not run')\n")
        desk = make_desk()
        desk.fetch_source = lambda url: SOURCE_PAGE
        desk.c["prospect_scanner"] = {"node": sys.executable, "cli": os.path.join(root, "dist", "index.js")}
        desk.scan_gate_fetch = lambda *a: self.fail("an old CLI must not fetch anything")
        p = desk.products["aeorank"]
        p.c["prospect_scan"] = dict(p.c["prospect_scan"], min_cli_version="0.1.0")
        for v in ("0.1.1", "0.1.2"):
            json.dump({"name": "aeorank-cli", "version": v}, open(os.path.join(root, "package.json"), "w"))
            rec = desk.run_prospect_scan(p, {"website": "https://ledgerly.example/", "source_url": "https://directory.test/partner/ledgerly/"})
            if v == "0.1.1":
                self.assertEqual((rec["status"], rec["error"], rec["tool_version"]), ("failed", fd.KNOWN_BUG, "0.1.1"))
                self.assertIn("#33", rec["detail"])
            else:                                               # passes the version rule; stops at DNS (ledgerly.example does not resolve)
                self.assertNotEqual(rec.get("error"), fd.KNOWN_BUG)
        self.assertEqual(p.c["prospect_scan"]["min_cli_version"], "0.1.0")

    # --- DNS rebinding: resolve once, validate, connect to exactly that address
    def test_gate_connects_to_the_validated_address_only(self):
        desk = make_desk()
        hosts = {"ledgerly.example", "www.ledgerly.example"}
        answers = [["93.184.216.34"], ["127.0.0.1"]]            # the resolver changes its answer after the check
        calls, connects, seen = [], [], {}

        def resolver(host):
            calls.append(host)
            return answers[min(len(calls), len(answers)) - 1]
        desk.resolve = resolver

        class FakeTLS:                                           # records SNI; the test peer speaks plain HTTP
            def wrap_socket(self, sock, server_hostname=None):
                seen["sni"] = server_hostname
                return sock
        desk.tls_context = lambda: FakeTLS()

        def peer(sock):
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            seen["request"] = data.decode()
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\nConnection: close\r\n\r\nLedgerly")
            sock.close()

        real = fd.socket.create_connection

        def fake_connect(addr, timeout=None, *a, **k):
            connects.append(addr)
            mine, theirs = socket.socketpair()
            threading.Thread(target=peer, args=(theirs,), daemon=True).start()
            return mine
        fd.socket.create_connection = fake_connect
        try:
            budget = {"left": 10, "lock": threading.Lock()}
            ok = desk.scan_gate_fetch({"url": "https://ledgerly.example/about?x=1", "method": "GET", "user_agent": "AEOrank/1.0"}, hosts, budget, [])
            self.assertEqual(ok["status"], 200, ok)
            self.assertEqual(fd.base64.b64decode(ok["body_b64"]), b"Ledgerly")
            self.assertEqual(connects, [("93.184.216.34", 443)])   # the checked address, not a second lookup
            self.assertEqual(len(calls), 1)                        # one resolution per request
            self.assertEqual(seen["sni"], "ledgerly.example")
            self.assertTrue(seen["request"].startswith("GET /about?x=1 HTTP/1.1\r\n"), seen["request"])
            self.assertIn("\r\nHost: ledgerly.example\r\n", seen["request"])
            # the next request resolves again, gets the private answer, and is refused without connecting
            bad = desk.scan_gate_fetch({"url": "https://ledgerly.example/", "method": "GET"}, hosts, budget, [])
            self.assertIn("public addresses only", bad["error"])
            self.assertEqual(connects, [("93.184.216.34", 443)])
            # a mixed answer (one public, one private) is refused too
            desk.resolve = lambda host: ["93.184.216.34", "10.0.0.5"]
            self.assertIn("public addresses only", desk.scan_gate_fetch({"url": "https://ledgerly.example/", "method": "GET"}, hosts, budget, [])["error"])
            self.assertEqual(len(connects), 1)
        finally:
            fd.socket.create_connection = real


if __name__ == "__main__":
    unittest.main(verbosity=2)
