#!/usr/bin/env python3
"""Unit tests for the fleet desk's rules, no volary needed. Synthetic data only.

    python3 -I tests/test_desk.py
"""
import hashlib
import hmac
import json
import os
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
