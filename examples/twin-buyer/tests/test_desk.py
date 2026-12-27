#!/usr/bin/env python3
"""The twin desk's rules and purchase flow, no volary needed. FAKE money only.

    python3 -I tests/test_desk.py
"""
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from world import World, td, ROOT  # noqa: E402
import ed25519  # noqa: E402
from rails.base import RailError  # noqa: E402
from rails.stripe_issuing import StripeIssuingRail, form_encode  # noqa: E402
from fakes.fakecard import stripe_signature  # noqa: E402
import fleet  # noqa: E402


class Ed25519(unittest.TestCase):
    def test_rfc8032_vector_1(self):
        sk = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        pk = ed25519.public_key(sk)
        self.assertEqual(pk.hex(), "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = ed25519.sign(sk, b"")
        self.assertEqual(sig.hex(), "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb882"
                                    "1590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertTrue(ed25519.verify(pk, b"", sig))
        self.assertFalse(ed25519.verify(pk, b"x", sig))


class DecisionTable(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_recurring_item_within_caps_is_bought_automatically(self):
        out = self.w.propose("roaster.proof.test", "coffee-1kg")
        self.assertEqual((out["decision"], out["rule"], out["status"]), ("auto", "6_recurring", "ready"))
        code, res = self.w.buy(out["intent_id"])
        self.assertEqual(code, 200, res)
        self.assertEqual(res["status"], "bought")
        self.assertEqual(len(self.w.approved_auths()), 1)
        self.assertEqual(self.w.approved_auths()[0]["amount"], 2400)

    def test_new_shop_asks_and_reject_buys_nothing(self):
        out = self.w.propose("cleanshop.proof.test", "detergent-3l")
        self.assertEqual((out["decision"], out["rule"], out["status"]), ("ask", "4_new_shop", "asking"))
        code, res = self.w.buy(out["intent_id"])
        self.assertEqual(code, 409)                                   # no buying while it asks
        self.w.approve(out["intent_id"], "reject")
        code, res = self.w.buy(out["intent_id"])
        self.assertEqual((code, res["status"]), (409, "rejected"))
        self.assertEqual(self.w.issuer.authorizations, [])

    def test_new_shop_approved_is_bought(self):
        out = self.w.propose("cleanshop.proof.test", "detergent-3l")
        self.w.approve(out["intent_id"])
        code, res = self.w.buy(out["intent_id"])
        self.assertEqual((code, res["status"]), (200, "bought"))

    def test_over_item_cap_asks(self):
        out = self.w.propose("homegoods.proof.test", "air-purifier")      # 89.00 + tax > 40.00 cap
        self.assertEqual((out["decision"], out["rule"]), ("ask", "5_over_item_cap"))
        self.w.approve(out["intent_id"])
        code, res = self.w.buy(out["intent_id"])
        self.assertEqual((code, res["status"]), (200, "bought"))      # approved over-cap goes through LOCK B

    def test_over_hard_max_is_refused_without_asking(self):
        out = self.w.propose("homegoods.proof.test", "robot-vacuum")     # 349.00 > 300.00
        self.assertEqual((out["decision"], out["rule"], out["status"]), ("refuse", "3_hard_max", "refused"))
        self.assertNotIn("approval_id", self.w.intent(out["intent_id"]))
        self.assertEqual(self.w.desk.s["approvals"], {})
        code, res = self.w.buy(out["intent_id"])
        self.assertEqual(code, 409)
        self.assertEqual(self.w.issuer.authorizations, [])

    def test_new_product_at_known_shop_asks(self):
        out = self.w.propose("roaster.proof.test", "espresso-1kg")
        self.assertEqual((out["decision"], out["rule"]), ("ask", "7_new_product"))

    def test_recurring_price_rise_asks(self):
        self.w.shops["streamco.proof.test"].catalog["stream-monthly"]["price_minor"] = 1799
        out = self.w.propose("streamco.proof.test", "stream-monthly")
        self.assertEqual((out["decision"], out["rule"]), ("ask", "6_recurring_price_up"))

    def test_category_budget_asks(self):
        rules = self.w.desk.s["rules"]
        rules["categories"]["groceries"]["monthly"] = "30.00"
        self.assertEqual(self.w.buy(self.w.propose("roaster.proof.test", "coffee-1kg")["intent_id"])[0], 200)
        self.w.clock.offset += 2 * td.DAY                             # past the 24 h duplicate window
        out = self.w.propose("roaster.proof.test", "coffee-1kg")
        self.assertEqual((out["decision"], out["rule"]), ("ask", "5_over_category_budget"))

    def test_monthly_total_is_a_hard_refusal(self):
        self.w.desk.s["rules"]["monthly_total_max"] = "50.00"
        self.assertEqual(self.w.buy(self.w.propose("roaster.proof.test", "coffee-1kg")["intent_id"])[0], 200)
        out = self.w.propose("roaster.proof.test", "espresso-1kg")
        self.assertEqual((out["decision"], out["rule"]), ("refuse", "3_monthly_total"))

    def test_buyer_queue_gives_only_ready_intents(self):
        ask = self.w.propose("cleanshop.proof.test", "detergent-3l")
        auto = self.w.propose("roaster.proof.test", "coffee-1kg")
        code, nxt = self.w.desk.purchase_next("buyer", {})
        self.assertEqual(nxt["intent_id"], auto["intent_id"])
        self.w.buy(auto["intent_id"])
        self.assertTrue(self.w.desk.purchase_next("buyer", {})[1]["done"])
        self.w.approve(ask["intent_id"])
        self.assertEqual(self.w.desk.purchase_next("buyer", {})[1]["intent_id"], ask["intent_id"])


class Receipts(unittest.TestCase):
    def test_receipt_has_decision_approval_and_authorization_and_verifies(self):
        w = World()
        out = w.propose("cleanshop.proof.test", "detergent-3l")
        w.approve(out["intent_id"])
        code, res = w.buy(out["intent_id"])
        path = os.path.join(w.data, "receipts", res["receipt_id"] + ".json")
        r = json.load(open(path))
        self.assertEqual(r["decision"]["kind"], "approved")
        self.assertEqual(r["decision"]["rule"], "4_new_shop")
        ap = r["decision"]["approval"]
        self.assertEqual((ap["decided_by"], ap["amount_max_minor"]), ("person", 1850))
        self.assertTrue(ap["nonce"] and ap["intent_hash"] == r["intent_hash"])
        self.assertEqual(r["authorization"]["approved"], True)
        self.assertTrue(r["rail_refs"]["authorization_id"].startswith("iauth_"))
        self.assertEqual(r["card"]["last4"], w.cards["cards"]["household"]["last4"])
        self.assertEqual(r["rule_hash"], w.desk.rule_hash())
        self.assertTrue(td.verify_receipt(w.desk.receipt_pub, r))
        r2 = dict(r, amount_intended_minor=1)
        self.assertFalse(td.verify_receipt(w.desk.receipt_pub, r2))      # any edit breaks the signature
        it = w.intent(out["intent_id"])
        with self.assertRaises(FileExistsError):                          # written once
            w.desk.s["receipt_seq"] -= 1
            w.desk.write_receipt(it, None)

    def test_declined_charge_gets_a_receipt_with_the_decline(self):
        w = World()
        w.shops["roaster.proof.test"].overcharge = 500
        out = w.propose("roaster.proof.test", "coffee-1kg")
        code, res = w.buy(out["intent_id"])
        self.assertEqual(code, 402)
        r = json.load(open(os.path.join(w.data, "receipts", res["receipt_id"] + ".json")))
        self.assertEqual((r["decision"]["kind"], r["authorization"]["approved"]), ("auto", False))
        self.assertEqual(r["authorization"]["decline_reason"], "webhook_declined")
        self.assertTrue(td.verify_receipt(w.desk.receipt_pub, r))


class Rails(unittest.TestCase):
    def test_stripe_rail_refuses_live_keys(self):
        for k in ("sk_live_abc", "rk_live_abc", "", None, "pk_test_x"):
            with self.assertRaises(RailError):
                StripeIssuingRail(k, "whsec_x")

    def test_stripe_rail_builds_test_helper_requests_and_parses_events(self):
        seen = []

        class Resp:
            def __init__(self, b):
                self.b = b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self.b

        def opener(req, timeout):
            seen.append(req)
            return Resp(json.dumps({"id": "iauth_1", "approved": True, "request_history": [{"reason": "webhook_approved"}]}).encode())

        rail = StripeIssuingRail("rk_test_abc", "whsec_t", opener=opener)
        out = rail.test_authorization("ic_1", 1850, "usd", {"name": "Shop", "network_id": "N1", "category": "hardware_stores",
                                                            "category_code": "5251"})
        self.assertEqual(out["id"], "iauth_1")
        self.assertEqual(seen[0].full_url, "https://api.stripe.com/v1/test_helpers/issuing/authorizations")
        body = seen[0].data.decode()
        self.assertIn("merchant_data%5Bnetwork_id%5D=N1", body)
        self.assertNotIn("category_code", body)
        self.assertEqual(dict(form_encode({"a": {"b": 1}, "c": [1, 2]})), {"a[b]": "1", "c[]": "2"})
        ev = json.dumps({"type": "issuing_authorization.request", "livemode": False, "data": {"object": {
            "id": "iauth_9", "amount": 0, "currency": "usd", "card": {"id": "ic_1", "last4": "4242"},
            "pending_request": {"amount": 1850, "currency": "usd"}, "merchant_data": {"network_id": "N1", "name": "Shop"}}}}).encode()
        req = rail.parse_authorization_request({"Stripe-Signature": stripe_signature("whsec_t", ev)}, ev)
        self.assertEqual((req["amount"], req["merchant_network_id"]), (1850, "N1"))
        with self.assertRaises(RailError):
            rail.parse_authorization_request({"Stripe-Signature": stripe_signature("whsec_other", ev)}, ev)
        st, h, b = rail.authorization_response(True)
        self.assertEqual((st, json.loads(b)), (200, {"approved": True}))


class Manifests(unittest.TestCase):
    """The volary side: every agent tool reaches only the desk (deny-by-default egress), and only
    the buyer has a buy tool, which takes an intent id and nothing else."""

    def rendered(self):
        return {r: fleet.render(r, "demo", "desk.example.test", "*/15 * * * *") for r in fleet.ROLES}

    def test_tools_reach_only_the_desk(self):
        import re
        for role, y in self.rendered().items():
            self.assertNotIn("{{", y)
            urls = re.findall(r'url: "([^"]+)"', y)
            self.assertTrue(urls, role)
            for u in urls:
                self.assertTrue(u.startswith("https://desk.example.test/api/"), (role, u))
            self.assertNotIn("required_for", y)          # purchases use the desk outbox, not in-run approvals

    def test_only_buyer_can_buy_and_only_by_intent_id(self):
        r = self.rendered()
        for role, y in r.items():
            self.assertEqual("purchase/buy" in y, role == "buyer", role)
            self.assertEqual("/api/freeze" in y, role == "watcher", role)
            self.assertNotIn("/unfreeze", y)
        buy = r["buyer"].split("name: purchase_buy", 1)[1].split("- name:", 1)[0]
        self.assertIn("properties: {intent_id: {type: string}}", buy)
        self.assertIn("additionalProperties: false", buy)

    def test_each_agent_has_its_own_token(self):
        secrets_used = {role: re.search(r"secret: (\S+),", y).group(1) for role, y in self.rendered().items()}
        self.assertEqual(len(set(secrets_used.values())), len(secrets_used))


import re  # noqa: E402

if __name__ == "__main__":
    unittest.main(verbosity=2)
