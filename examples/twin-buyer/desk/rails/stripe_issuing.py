"""Rail over Stripe Issuing, TEST MODE ONLY. Not run by the tests against Stripe:
there are no keys in this repo and Claude does not create accounts or handle
keys. The owner plugs in his own sandbox keys later (README, "Phase B").

Guard rails in the code:
  - only test-mode keys are accepted (sk_test_... or rk_test_...); a live key
    is refused before any request is made;
  - the desk is meant to hold a RESTRICTED key (rk_test_...) with write access
    to Issuing cards (to freeze) and read access to authorizations, and no
    access to change spending controls. Whether Stripe's restricted-key
    permissions split Issuing that finely is still to be checked (DESIGN.md
    section 9, row 8); until it is, the admin path and the desk path use
    separate keys and the desk code never calls a limit-changing endpoint;
  - the real-time webhook is verified with the endpoint's whsec_ secret.

Endpoints used (Stripe API reference, Issuing):
  GET  /v1/issuing/cards/{id}?expand[]=number&expand[]=cvc   card details for checkout
  POST /v1/issuing/cards/{id}            status=inactive              freeze one card
  POST /v1/issuing/cardholders/{id}      status=inactive              freeze the cardholder
  GET  /v1/issuing/authorizations       created[gte], paged              reconcile
  GET  /v1/issuing/transactions         created[gte], paged              captures, force posts, refunds
  POST /v1/test_helpers/issuing/authorizations                        sandbox purchase
"""
import json
import urllib.error
import urllib.parse
import urllib.request

from .base import Rail, RailError, verify_stripe_signature

API = "https://api.stripe.com"


def is_test_key(key):
    return isinstance(key, str) and key.startswith(("sk_test_", "rk_test_"))


def form_encode(d, prefix=None):
    """Stripe's bracketed form encoding: {"merchant_data": {"name": "x"}} -> merchant_data[name]=x."""
    out = []
    for k, v in d.items():
        name = "%s[%s]" % (prefix, k) if prefix else k
        if isinstance(v, dict):
            out.extend(form_encode(v, name))
        elif isinstance(v, (list, tuple)):
            for x in v:
                out.append((name + "[]", str(x)))
        elif isinstance(v, bool):
            out.append((name, "true" if v else "false"))
        elif v is not None:
            out.append((name, str(v)))
    return out


class StripeIssuingRail(Rail):
    name = "stripe_issuing"

    def __init__(self, key, webhook_secret, api_version="2025-01-27.acacia", opener=None, base=API):
        if not is_test_key(key):
            raise RailError("refused: only Stripe test-mode keys (sk_test_ / rk_test_) are accepted here")
        self.key, self.webhook_secret, self.api_version, self.base = key, webhook_secret, api_version, base
        self.opener = opener or urllib.request.urlopen

    def _req(self, method, path, params=None):
        data, url = None, self.base + path
        enc = urllib.parse.urlencode(form_encode(params or {}))
        if method == "GET" and enc:
            url += "?" + enc
        elif enc:
            data = enc.encode()
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.key, "Stripe-Version": self.api_version,
            "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with self.opener(req, timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RailError("stripe refused: HTTP %s" % e.code) from None
        except OSError:
            raise RailError("stripe unreachable") from None

    def card_for_checkout(self, card_id):
        c = self._req("GET", "/v1/issuing/cards/%s" % urllib.parse.quote(card_id), {"expand": ["number", "cvc"]})
        return {"number": c["number"], "exp_month": c["exp_month"], "exp_year": c["exp_year"], "cvc": c["cvc"]}

    def test_authorization(self, card_id, amount, currency, merchant_data):
        md = {k: v for k, v in merchant_data.items() if k in ("name", "network_id", "category", "city", "country", "url")}
        a = self._req("POST", "/v1/test_helpers/issuing/authorizations",
                      {"card": card_id, "amount": amount, "currency": currency, "merchant_data": md})
        return {"id": a["id"], "approved": a.get("approved"), "reason": (a.get("request_history") or [{}])[-1].get("reason")}

    def freeze_card(self, card_id):
        return self._req("POST", "/v1/issuing/cards/%s" % urllib.parse.quote(card_id), {"status": "inactive"})

    def freeze_all(self, cardholder_id, card_ids):
        for cid in card_ids:
            self.freeze_card(cid)
        return self._req("POST", "/v1/issuing/cardholders/%s" % urllib.parse.quote(cardholder_id), {"status": "inactive"})

    def _all(self, path, since=None, max_pages=50):
        """Every object, page by page (Stripe lists hold at most 100 per page)."""
        params, data = {"limit": 100}, []
        if since:
            params["created"] = {"gte": int(since)}
        for _ in range(max_pages):
            out = self._req("GET", path, params)
            data.extend(out.get("data", []))
            if not out.get("has_more") or not out.get("data"):
                return data
            params["starting_after"] = out["data"][-1]["id"]
        raise RailError("too many pages; reconcile more often")

    def list_transactions(self, since=None):
        return [{"id": t["id"], "type": t["type"], "card": t["card"] if isinstance(t["card"], str) else t["card"]["id"],
                 "authorization": t.get("authorization"), "amount": abs(int(t["amount"])), "currency": t["currency"],
                 "created": t.get("created")}
                for t in self._all("/v1/issuing/transactions", since)]

    def list_authorizations(self, since=None):
        return [{"id": a["id"], "card": a["card"]["id"], "amount": a["amount"], "currency": a["currency"],
                 "approved": a["approved"], "merchant": {"network_id": a["merchant_data"].get("network_id"),
                                                         "name": a["merchant_data"].get("name")}}
                for a in self._all("/v1/issuing/authorizations", since)]

    def parse_authorization_request(self, headers, body):
        ok, why = verify_stripe_signature(self.webhook_secret, headers.get("Stripe-Signature"), body)
        if not ok:
            raise RailError(why)
        ev = json.loads(body)
        if ev.get("type") != "issuing_authorization.request":
            raise RailError("not an authorization request")
        if ev.get("livemode"):
            raise RailError("refused: live-mode event")
        o = ev["data"]["object"]
        pr = o.get("pending_request") or {}
        md = o.get("merchant_data") or {}
        return {"authorization_id": o["id"], "card_id": o["card"]["id"], "last4": o["card"].get("last4"),
                "amount": int(pr.get("amount", o.get("amount", 0))), "currency": pr.get("currency", o.get("currency")),
                "merchant_network_id": md.get("network_id"), "merchant_name": md.get("name"), "category": md.get("category")}

    def authorization_response(self, approved):
        return 200, {"Content-Type": "application/json", "Stripe-Version": self.api_version}, \
            json.dumps({"approved": bool(approved)}).encode()
