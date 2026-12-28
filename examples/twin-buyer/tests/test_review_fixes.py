#!/usr/bin/env python3
"""One test per fix from the twin-buyer review (blocker + major findings 1-6).
FAKE money only, no volary, no network:  python3 -I tests/test_review_fixes.py
"""
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from world import World, td  # noqa: E402
import twin_admin  # noqa: E402
from rails.stripe_issuing import StripeIssuingRail  # noqa: E402


class ShopErrorAfterCharge(unittest.TestCase):
    """Finding 1: the issuer approved, the shop's answer was lost. Money moved, so the desk must count it."""

    def test_lost_shop_answer_counts_as_spent_and_blocks_a_second_charge(self):
        w = World()
        shop = w.shops["roaster.proof.test"]
        real = shop.checkout
        calls = []

        def lost(items, card, addr, key):
            calls.append(key)
            real(items, card, addr, key)
            raise TimeoutError("shop answer lost")
        shop.checkout = lost
        it = w.propose("roaster.proof.test", "coffee-1kg")
        code, out = w.buy(it["intent_id"])
        self.assertEqual(code, 202)
        self.assertEqual(out["status"], "charged_unconfirmed")
        self.assertTrue(out["authorization"]["charged"])
        self.assertEqual(out["authorization"]["amount"], 2400)          # the issuer's amount
        self.assertEqual(calls, [it["intent_id"]] * 2)                   # asked again with the SAME idempotency key
        self.assertEqual(w.desk._spent(0), 2400)
        self.assertTrue(any(f["kind"] == "charged_unconfirmed" for f in w.desk.s["flags"]))
        shop.checkout = real
        again = w.propose("roaster.proof.test", "coffee-1kg")
        self.assertEqual((again["decision"], again["rule"]), ("refuse", "8_duplicate"))
        self.assertEqual(len(w.approved_auths()), 1)

    def test_retry_that_gets_the_stored_order_is_bought(self):
        w = World()
        shop = w.shops["roaster.proof.test"]
        real, n = shop.checkout, []

        def once(items, card, addr, key):
            r = real(items, card, addr, key)
            if not n:
                n.append(1)
                raise TimeoutError("lost")
            return r
        shop.checkout = once
        it = w.propose("roaster.proof.test", "coffee-1kg")
        self.assertEqual(w.buy(it["intent_id"])[0], 200)
        self.assertEqual(w.intent(it["intent_id"])["status"], "bought")
        self.assertEqual(len(w.approved_auths()), 1)


class StoredValueUnderAnotherCategory(unittest.TestCase):
    """Finding 2: a grocery shop lists a gift card as 'groceries'."""

    def test_gift_card_at_a_grocery_shop_is_refused_and_never_reaches_the_issuer(self):
        w = World()
        cat = w.shops["roaster.proof.test"].catalog
        cat["coffee-card"] = {"name": "Coffee gift card $50", "price_minor": 5000, "category": "groceries"}
        cat["beans-plus"] = {"name": "Prepaid coffee club, 6 months", "price_minor": 5000, "category": "groceries"}
        for sku in ("coffee-card", "beans-plus"):
            out = w.propose("roaster.proof.test", sku)
            self.assertEqual((out["decision"], out["rule"]), ("refuse", "2_stored_value_item"), sku)
            self.assertEqual(w.buy(out["intent_id"])[0], 409)
        self.assertEqual(w.issuer.authorizations, [])

    def test_approval_card_shows_the_sku(self):
        w = World()
        out = w.propose("homegoods.proof.test", "air-purifier")
        it = w.intent(out["intent_id"])
        H = td.make_handler(w.desk)
        h = H.__new__(H)
        page = h.card(w.desk.s["approvals"][it["approval_id"]], "x")
        self.assertIn("sku air-purifier", page)


class RecurringGap(unittest.TestCase):
    """Finding 3: a hijacked shopper proposing coffee every day."""

    def test_daily_proposals_auto_buy_only_at_the_rule_rhythm(self):
        w = World()
        auto = asked = 0
        for _ in range(28):
            out = w.propose("roaster.proof.test", "coffee-1kg")
            if out["decision"] == "auto":
                self.assertEqual(w.buy(out["intent_id"])[0], 200)
                auto += 1
            elif out["rule"] == "6_recurring_too_soon":
                asked += 1
            w.clock.offset += td.DAY + 1
        self.assertLessEqual(auto, 3)          # every 12 days at most (was 21 in 28 days)
        self.assertGreater(asked, 20)


class SingleCardFreeze(unittest.TestCase):
    """Finding 4: the issuer call fails; the desk must still refuse the card and retry."""

    def test_failed_issuer_call_still_stops_the_card_and_is_retried(self):
        w = World()
        real = w.rail.freeze_card

        def down(cid):
            raise td.RailError("down")
        w.rail.freeze_card = down
        out = w.desk.freeze("watcher", w.card("groceries"))
        self.assertFalse(out["issuer_ok"])
        it = w.propose("roaster.proof.test", "coffee-1kg")
        self.assertEqual((it["decision"], it["rule"]), ("refuse", "1_card_frozen"))
        # a charge that skips the desk's queue is declined at the webhook too
        a = w.issuer.test_authorization(w.env["TWIN_ISSUER_KEY"], w.card("groceries"), 100, "usd",
                                        w.shops["roaster.proof.test"].merchant_data())
        self.assertFalse(a["approved"])
        self.assertEqual(w.desk.s["auths"][-1]["reason"], "card_frozen")
        w.rail.freeze_card = real
        code, r = w.desk.reconcile("watcher", {})
        self.assertEqual(r["issuer_freeze_pending"], [])
        self.assertEqual(w.issuer.cards[w.card("groceries")]["status"], "inactive")


class Captures(unittest.TestCase):
    """Finding 5: captures, force posts and refunds, and paging on Stripe."""

    def test_over_capture_and_force_post_are_flagged_and_freeze_the_card(self):
        w = World()
        it = w.propose("roaster.proof.test", "coffee-1kg")
        self.assertEqual(w.buy(it["intent_id"])[0], 200)
        auth = w.intent(it["intent_id"])["authorization_id"]
        w.issuer.capture(auth, 2400)
        _, r = w.desk.reconcile("watcher", {})
        self.assertEqual([s["kind"] for s in r["settlements"]], ["capture"])
        self.assertEqual(r["unexpected"], [])
        w.issuer.capture(auth, 500)                                     # a "tip" on top
        _, r = w.desk.reconcile("watcher", {})
        self.assertEqual([s["kind"] for s in r["settlements"]], ["over_capture"])
        self.assertEqual(w.issuer.cards[w.card("groceries")]["status"], "inactive")
        w.issuer.force_post(w.card("household"), 999)                   # offline, no authorization, no webhook
        w.issuer.refund(auth, 500)
        _, r = w.desk.reconcile("watcher", {})
        self.assertEqual(sorted(s["kind"] for s in r["settlements"]), ["refund", "unexpected"])
        self.assertEqual(w.issuer.cards[w.card("household")]["status"], "inactive")
        self.assertEqual(w.intent(it["intent_id"])["amount_refunded_minor"], 500)
        self.assertEqual(w.desk.reconcile("watcher", {})[1]["settlements"], [])    # each transaction once

    def test_stripe_lists_are_paged(self):
        pages, seen = [], []

        def opener(req, timeout):
            seen.append(req.full_url)
            n = len(seen)
            data = [{"id": "ipi_%d_%d" % (n, i), "type": "capture", "card": "ic_1", "authorization": "iauth_x",
                     "amount": -100, "currency": "usd", "created": 1} for i in range(100 if n < 3 else 5)]
            body = json.dumps({"data": data, "has_more": n < 3}).encode()

            class R(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False
            return R(body)
        rail = StripeIssuingRail("rk_test_x", "whsec_x", opener=opener)
        txs = rail.list_transactions(since=1700000000)
        self.assertEqual(len(txs), 205)
        self.assertIn("starting_after=ipi_2_99", seen[2])
        self.assertIn("created%5Bgte%5D=1700000000", seen[0])
        self.assertEqual(txs[0]["amount"], 100)


class IssuerDrift(unittest.TestCase):
    """Finding 6: do not trust the key split on a real issuer; the person's side checks for drift."""

    def test_drift_check_reports_loosened_limits_and_reactivated_cards(self):
        w = World()
        self.assertEqual(twin_admin.check_drift(w.admin, w.person, w.cards), [])
        # what a too-broad desk key could do on a real issuer (the fake refuses it, so use the admin key)
        w.issuer.update_card(w.env["FAKECARD_ADMIN_KEY"], w.card("groceries"),
                             spending_controls={"spending_limits": [{"amount": 10 ** 7, "interval": "per_authorization"}]})
        frozen = w.card("household")
        w.desk.freeze("watcher", frozen)
        w.issuer.update_card(w.env["FAKECARD_ADMIN_KEY"], frozen, status="active")
        got = twin_admin.check_drift(w.admin, w.person, w.cards, expect_active={frozen: False})
        self.assertEqual(sorted(p["problem"] for p in got), ["reactivated_without_the_person", "spending_controls_changed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
