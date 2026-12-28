#!/usr/bin/env python3
"""fakecard: a local FAKE card issuer for the twin-buyer demo. No real money,
no real cards, no network. Standard library only.

It copies the parts of Stripe Issuing the twin relies on, so the same desk code
can later talk to Stripe Issuing test mode instead (desk/rails/stripe_issuing.py):

  - cardholders and virtual cards, each with `status` (active | inactive) and
    `spending_controls`: `spending_limits` [{amount, interval}] with interval
    per_authorization | daily | monthly | all_time, `allowed_categories` and
    `blocked_categories` (merchant category names, as Stripe names them);
  - the real-time authorization webhook: for every authorization the issuer
    first applies status and spending controls (they run before the webhook,
    as on Stripe), then POSTs an `issuing_authorization.request` event, signed
    with a Stripe-Signature header, and waits at most `webhook_timeout` seconds
    (2 s, like Stripe). No answer in time, an error, or anything but
    {"approved": true} = DECLINED (we model the timeout setting "decline");
  - two keys. The ADMIN key (the person's own) may create cards, change limits
    and reactivate. The PAYMENT key (the desk's everyday key, a stand-in for a
    Stripe restricted key) may read card details for checkout, list
    authorizations and set a card or cardholder INACTIVE, nothing else. So the
    desk cannot raise a limit or unfreeze, even if it is compromised.

Card numbers are fake (they start 4000 0000 and fail no checks because nothing
checks them). They live only in this process's memory.

Serve over HTTP for the proof volary:  python3 -I fakecard.py serve --port 4093
(keys and webhook come from the environment: FAKECARD_ADMIN_KEY,
FAKECARD_PAYMENT_KEY, FAKECARD_WEBHOOK_SECRET, FAKECARD_WEBHOOK_URL).
"""
import argparse
import calendar
import hashlib
import hmac
import http.server
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request

# Merchant category codes the demo uses, by Stripe's category names.
MCC = {
    "5411": "grocery_stores_supermarkets",
    "5499": "miscellaneous_food_stores",
    "5251": "hardware_stores",
    "5719": "miscellaneous_home_furnishing_specialty_stores",
    "5968": "direct_marketing_continuity_subscription",
    "5815": "digital_goods_media",
    "4111": "commuter_transport_and_ferries",
    "6540": "non_fi_stored_value_card_purchase_load",
    "4829": "wires_money_orders",
    "6051": "non_fi_money_orders",
    "7995": "betting_casino_gambling",
    "6011": "automated_cash_disburse",
}


class IssuerError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def stripe_signature(secret, body, t=None):
    t = int(time.time()) if t is None else t
    return "t=%d,v1=%s" % (t, hmac.new(secret.encode(), b"%d." % t + body, hashlib.sha256).hexdigest())


class FakeIssuer:
    def __init__(self, admin_key, payment_key, webhook_secret, webhook=None, webhook_timeout=2.0, clock=time.time):
        self.keys = {admin_key: "admin", payment_key: "payment"}
        self.webhook_secret = webhook_secret
        self.webhook = webhook            # callable(headers: dict, body: bytes) -> (status, body bytes), or a URL
        self.webhook_timeout = webhook_timeout
        self.clock = clock
        self.cardholders, self.cards, self.authorizations, self.transactions = {}, {}, [], []
        self.lock = threading.RLock()

    # --- keys
    def _role(self, key):
        role = self.keys.get(key or "")
        if not role:
            raise IssuerError(401, "invalid key")
        return role

    def _admin(self, key):
        if self._role(key) != "admin":
            raise IssuerError(403, "this key may not do that (admin key needed)")

    # --- admin: cards and limits
    def create_cardholder(self, key, name, spending_controls=None):
        self._admin(key)
        with self.lock:
            cid = "ich_" + secrets.token_hex(6)
            self.cardholders[cid] = {"id": cid, "name": name, "status": "active",
                                     "spending_controls": _controls(spending_controls)}
            return dict(self.cardholders[cid])

    def create_card(self, key, cardholder, purpose, spending_controls=None):
        self._admin(key)
        with self.lock:
            if cardholder not in self.cardholders:
                raise IssuerError(404, "no such cardholder")
            cid = "ic_" + secrets.token_hex(6)
            number = "40000000" + "".join(secrets.choice("0123456789") for _ in range(8))
            self.cards[cid] = {"id": cid, "cardholder": cardholder, "purpose": purpose, "status": "active",
                               "last4": number[-4:], "number": number, "exp_month": 12, "exp_year": 2030,
                               "cvc": "%03d" % secrets.randbelow(1000), "spending_controls": _controls(spending_controls)}
            return self.public_card(cid)

    def public_card(self, cid):
        c = self.cards[cid]
        return {k: c[k] for k in ("id", "cardholder", "purpose", "status", "last4", "spending_controls")}

    def update_card(self, key, cid, status=None, spending_controls=None):
        return self._update(key, self.cards, cid, status, spending_controls)

    def update_cardholder(self, key, cid, status=None, spending_controls=None):
        return self._update(key, self.cardholders, cid, status, spending_controls)

    def _update(self, key, table, cid, status, spending_controls):
        role = self._role(key)
        with self.lock:
            if cid not in table:
                raise IssuerError(404, "not found")
            if spending_controls is not None or (status is not None and status != "inactive"):
                if role != "admin":
                    raise IssuerError(403, "the payment key may only set status=inactive")
            if status is not None:
                if status not in ("active", "inactive"):
                    raise IssuerError(400, "bad status")
                table[cid]["status"] = status
            if spending_controls is not None:
                table[cid]["spending_controls"] = _controls(spending_controls)
            return {"id": cid, "status": table[cid]["status"]}

    # --- payment key: checkout details, freeze, reconcile
    def card_details(self, key, cid):
        self._role(key)
        with self.lock:
            c = self.cards.get(cid)
            if not c:
                raise IssuerError(404, "no such card")
            return {"number": c["number"], "exp_month": c["exp_month"], "exp_year": c["exp_year"], "cvc": c["cvc"]}

    def freeze_all(self, key, cardholder):
        self._role(key)
        with self.lock:
            n = 0
            for c in self.cards.values():
                if c["cardholder"] == cardholder:
                    c["status"] = "inactive"
                    n += 1
            if cardholder in self.cardholders:
                self.cardholders[cardholder]["status"] = "inactive"
            return {"cards_frozen": n}

    def list_authorizations(self, key, card=None):
        self._role(key)
        with self.lock:
            return [dict(a) for a in self.authorizations if card is None or a["card"] == card]

    def list_transactions(self, key, since=None):
        self._role(key)
        with self.lock:
            return [dict(t) for t in self.transactions if since is None or t["created"] >= since]

    # --- the merchant side: captures, force posts, refunds (Stripe: issuing transactions)
    def capture(self, auth_id, amount):
        """The merchant settles an authorization; `amount` may be larger (tips, holds) as on real networks."""
        with self.lock:
            a = next(x for x in self.authorizations if x["id"] == auth_id and x["approved"])
            return self._tx("capture", a["card"], amount, a["currency"], auth_id)

    def force_post(self, card_id, amount, currency="usd"):
        """An offline charge with no authorization (and so no webhook)."""
        with self.lock:
            return self._tx("capture", card_id, amount, currency, None)

    def refund(self, auth_id, amount):
        with self.lock:
            a = next(x for x in self.authorizations if x["id"] == auth_id)
            return self._tx("refund", a["card"], -amount, a["currency"], auth_id)

    def _tx(self, kind, card, amount, currency, auth_id):
        t = {"id": "ipi_" + secrets.token_hex(8), "type": kind, "card": card, "authorization": auth_id,
             "amount": amount, "currency": currency, "created": self.clock()}
        self.transactions.append(t)
        return dict(t)

    # --- the merchant side: an authorization
    def authorize(self, number, exp_month, exp_year, cvc, amount, currency, merchant_data):
        """Called by a merchant (the fake shop) or by the test helper below.
        Returns the authorization record (never the card number)."""
        with self.lock:
            card = next((c for c in self.cards.values() if hmac.compare_digest(c["number"], str(number))), None)
            if card is None or (card["exp_month"], card["exp_year"], card["cvc"]) != (exp_month, exp_year, str(cvc)):
                return self._record(None, amount, currency, merchant_data, False, "card_not_recognized")
            return self._authorize(card, amount, currency, merchant_data)

    def test_authorization(self, key, cid, amount, currency, merchant_data):
        """Like Stripe's POST /v1/test_helpers/issuing/authorizations: an
        authorization as if a merchant had charged card `cid`."""
        self._role(key)
        with self.lock:
            card = self.cards.get(cid)
            if card is None:
                raise IssuerError(404, "no such card")
            return self._authorize(card, amount, currency, merchant_data)

    def _authorize(self, card, amount, currency, merchant_data):
        if not isinstance(amount, int) or amount <= 0:
            return self._record(card, amount, currency, merchant_data, False, "invalid_amount")
        holder = self.cardholders[card["cardholder"]]
        if card["status"] != "active" or holder["status"] != "active":
            return self._record(card, amount, currency, merchant_data, False, "card_inactive")
        category = MCC.get(str(merchant_data.get("category_code", "")), "unknown")
        merchant_data = dict(merchant_data, category=category)
        for who, obj in (("cardholder", holder), ("card", card)):
            why = self._controls_problem(obj["spending_controls"], who, card, holder, amount, category)
            if why:
                return self._record(card, amount, currency, merchant_data, False, why)
        auth_id = "iauth_" + secrets.token_hex(8)
        approved, why = self._ask_webhook(auth_id, card, amount, currency, merchant_data)
        return self._record(card, amount, currency, merchant_data, approved, why, auth_id)

    def _controls_problem(self, sc, who, card, holder, amount, category):
        if sc["blocked_categories"] and category in sc["blocked_categories"]:
            return "%s_blocked_category" % who
        if sc["allowed_categories"] and category not in sc["allowed_categories"]:
            return "%s_category_not_allowed" % who
        for lim in sc["spending_limits"]:
            iv = lim["interval"]
            if iv == "per_authorization":
                if amount > lim["amount"]:
                    return "%s_spending_limit_per_authorization" % who
                continue
            start = self._window_start(iv)
            used = sum(a["amount"] for a in self.authorizations if a["approved"] and a["created"] >= start and
                       (a["card"] == card["id"] if who == "card" else a["cardholder"] == holder["id"]))
            if used + amount > lim["amount"]:
                return "%s_spending_limit_%s" % (who, iv)
        return None

    def _window_start(self, interval):
        now = self.clock()
        if interval == "daily":
            return now - now % 86400
        if interval == "monthly":
            t = time.gmtime(now)
            return calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0))
        return 0

    def _ask_webhook(self, auth_id, card, amount, currency, merchant_data):
        if self.webhook is None:
            return False, "no_webhook"
        event = {"id": "evt_" + secrets.token_hex(8), "type": "issuing_authorization.request", "created": int(self.clock()),
                 "data": {"object": {"id": auth_id, "object": "issuing.authorization", "amount": amount, "currency": currency,
                                     "approved": False, "status": "pending",
                                     "card": {"id": card["id"], "last4": card["last4"], "cardholder": card["cardholder"]},
                                     "merchant_data": merchant_data,
                                     "pending_request": {"amount": amount, "currency": currency}}}}
        body = json.dumps(event, sort_keys=True).encode()
        headers = {"Stripe-Signature": stripe_signature(self.webhook_secret, body, int(time.time())),
                   "Content-Type": "application/json"}
        box = {}

        def call():
            try:
                if callable(self.webhook):
                    box["r"] = self.webhook(headers, body)
                else:
                    req = urllib.request.Request(self.webhook, data=body, headers=headers, method="POST")
                    with urllib.request.urlopen(req, timeout=self.webhook_timeout) as r:
                        box["r"] = (r.status, r.read())
            except Exception as e:  # noqa: BLE001 - any failure is a decline
                box["e"] = type(e).__name__

        t = threading.Thread(target=call, daemon=True)
        t.start()
        t.join(self.webhook_timeout)
        if t.is_alive():
            return False, "webhook_timeout"
        if "r" not in box:
            return False, "webhook_error"
        status, raw = box["r"]
        try:
            ans = json.loads(raw)
        except ValueError:
            return False, "webhook_bad_response"
        if status == 200 and ans.get("approved") is True:
            return True, None
        return False, "webhook_declined"

    def _record(self, card, amount, currency, merchant_data, approved, reason, auth_id=None):
        a = {"id": auth_id or "iauth_" + secrets.token_hex(8), "card": card["id"] if card else None,
             "cardholder": card["cardholder"] if card else None, "last4": card["last4"] if card else None,
             "amount": amount, "currency": currency, "approved": approved, "reason": reason,
             "merchant": {"name": merchant_data.get("name"), "network_id": merchant_data.get("network_id"),
                          "category": merchant_data.get("category") or MCC.get(str(merchant_data.get("category_code", "")), "unknown")},
             "created": self.clock()}
        self.authorizations.append(a)
        return dict(a)


def _controls(sc):
    sc = dict(sc or {})
    return {"spending_limits": [dict(amount=int(x["amount"]), interval=x["interval"]) for x in sc.get("spending_limits", [])],
            "allowed_categories": list(sc.get("allowed_categories") or []),
            "blocked_categories": list(sc.get("blocked_categories") or [])}


# ------------------------------------------------------------------ HTTP (for the proof volary)
def serve(issuer, port, host="127.0.0.1"):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):   # no request logging: bodies carry card details
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                a = json.loads(self.rfile.read(min(n, 65536)) or b"{}")
                key = (self.headers.get("Authorization") or "").replace("Bearer ", "", 1)
                p = self.path
                if p == "/v1/authorize":          # merchant network entry, no key
                    out = issuer.authorize(a["number"], a["exp_month"], a["exp_year"], a["cvc"], a["amount"], a["currency"], a["merchant_data"])
                elif p == "/v1/card_details":
                    out = issuer.card_details(key, a["card"])
                elif p == "/v1/cards/update":
                    out = issuer.update_card(key, a["card"], a.get("status"), a.get("spending_controls"))
                elif p == "/v1/cardholders/update":
                    out = issuer.update_cardholder(key, a["cardholder"], a.get("status"), a.get("spending_controls"))
                elif p == "/v1/freeze_all":
                    out = issuer.freeze_all(key, a["cardholder"])
                elif p == "/v1/authorizations":
                    out = {"data": issuer.list_authorizations(key, a.get("card"))}
                elif p == "/v1/transactions":
                    out = {"data": issuer.list_transactions(key, a.get("since"))}
                elif p == "/v1/test_helpers/authorize":
                    out = issuer.test_authorization(key, a["card"], a["amount"], a["currency"], a["merchant_data"])
                else:
                    raise IssuerError(404, "not found")
                code = 200
            except IssuerError as e:
                code, out = e.code, {"error": str(e)}
            except (KeyError, ValueError, TypeError):
                code, out = 400, {"error": "bad request"}
            b = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

    srv = http.server.ThreadingHTTPServer((host, port), H)
    return srv


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["serve"])
    ap.add_argument("--port", type=int, default=4093)
    o = ap.parse_args()
    env = os.environ
    iss = FakeIssuer(env["FAKECARD_ADMIN_KEY"], env["FAKECARD_PAYMENT_KEY"], env["FAKECARD_WEBHOOK_SECRET"],
                     webhook=env.get("FAKECARD_WEBHOOK_URL"))
    print("fakecard on 127.0.0.1:%d (FAKE issuer, no real money)" % o.port)
    serve(iss, o.port).serve_forever()
