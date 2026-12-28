"""Rail over the local fake issuer (fakes/fakecard.py), in-process or over HTTP."""
import json
import urllib.error
import urllib.request

from .base import Rail, RailError, verify_stripe_signature


class FakeCardRail(Rail):
    name = "fakecard"

    def __init__(self, issuer, payment_key, webhook_secret):
        """`issuer`: a fakes.fakecard.FakeIssuer, or the base URL of `fakecard.py serve`."""
        self.issuer, self.key, self.webhook_secret = issuer, payment_key, webhook_secret

    def _call(self, method, path, **body):
        if not isinstance(self.issuer, str):
            try:
                return getattr(self.issuer, method)(self.key, *body.values())
            except Exception as e:   # noqa: BLE001 - never echo arguments (card data)
                raise RailError("issuer refused: %s" % getattr(e, "code", type(e).__name__)) from None
        req = urllib.request.Request(self.issuer.rstrip("/") + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RailError("issuer refused: HTTP %s" % e.code) from None
        except OSError:
            raise RailError("issuer unreachable") from None

    def card_for_checkout(self, card_id):
        return self._call("card_details", "/v1/card_details", card=card_id)

    def test_authorization(self, card_id, amount, currency, merchant_data):
        return self._call("test_authorization", "/v1/test_helpers/authorize", card=card_id, amount=amount,
                          currency=currency, merchant_data=merchant_data)

    def freeze_card(self, card_id):
        return self._call("update_card", "/v1/cards/update", card=card_id, status="inactive")

    def freeze_all(self, cardholder_id, card_ids):
        return self._call("freeze_all", "/v1/freeze_all", cardholder=cardholder_id)

    def list_authorizations(self):
        out = self._call("list_authorizations", "/v1/authorizations", card=None)
        return out["data"] if isinstance(out, dict) else out

    def list_transactions(self, since=None):
        out = self._call("list_transactions", "/v1/transactions", since=since)
        return out["data"] if isinstance(out, dict) else out

    def parse_authorization_request(self, headers, body):
        ok, why = verify_stripe_signature(self.webhook_secret, headers.get("Stripe-Signature"), body)
        if not ok:
            raise RailError(why)
        ev = json.loads(body)
        if ev.get("type") != "issuing_authorization.request":
            raise RailError("not an authorization request")
        o = ev["data"]["object"]
        md = o.get("merchant_data") or {}
        return {"authorization_id": o["id"], "card_id": o["card"]["id"], "last4": o["card"].get("last4"),
                "amount": int((o.get("pending_request") or {}).get("amount", o["amount"])),
                "currency": (o.get("pending_request") or {}).get("currency", o["currency"]),
                "merchant_network_id": md.get("network_id"), "merchant_name": md.get("name"),
                "category": md.get("category")}

    def authorization_response(self, approved):
        return 200, {"Content-Type": "application/json"}, json.dumps({"approved": bool(approved)}).encode()
