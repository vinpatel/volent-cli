"""The one interface the twin desk uses to move money, so the local fake issuer
(fakecard) and Stripe Issuing test mode are interchangeable.

The desk holds only the rail's PAYMENT key (a restricted key). With it the
desk may: read a card's details for a checkout, ask for a test authorization
(sandbox only), list authorizations, and set cards INACTIVE. It may not create
cards, change spending limits or reactivate anything: that is the AdminRail,
used only by the person's own admin tool (desk/twin_admin.py) with the
person's own key. The desk process never gets that key.
"""
import hashlib
import hmac
import time

WEBHOOK_WINDOW_S = 300


class RailError(Exception):
    pass


def verify_stripe_signature(secret, header, body, now=None):
    """Stripe-Signature: t=<unix>,v1=<hex hmac-sha256 of "t.body">. Returns (ok, why)."""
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
    if abs((now or time.time()) - t) > WEBHOOK_WINDOW_S:
        return False, "stale timestamp"
    want = hmac.new(secret.encode(), b"%d." % t + body, hashlib.sha256).hexdigest()
    if any(hmac.compare_digest(want, s) for s in parts.get("v1", [])):
        return True, None
    return False, "bad signature"


class Rail:
    name = "base"

    def card_for_checkout(self, card_id):
        """{number, exp_month, exp_year, cvc} for one checkout. The caller must
        not log, store or return it."""
        raise NotImplementedError

    def test_authorization(self, card_id, amount, currency, merchant_data):
        """Sandbox only: an authorization as if `merchant_data` charged the card."""
        raise NotImplementedError

    def freeze_card(self, card_id):
        raise NotImplementedError

    def freeze_all(self, cardholder_id, card_ids):
        raise NotImplementedError

    def list_authorizations(self):
        """[{id, card, amount, currency, approved, merchant: {network_id, name}}]"""
        raise NotImplementedError

    def list_transactions(self, since=None):
        """Issuer transactions (captures, force posts, refunds) created at or after `since` (unix s):
        [{id, type: capture|refund, card, authorization (or None for a force post), amount, currency, created}]"""
        raise NotImplementedError

    def parse_authorization_request(self, headers, body):
        """Verify the issuer's signature and return the normalized request:
        {authorization_id, card_id, last4, amount, currency, merchant_network_id,
        merchant_name, category}. Raises RailError if it is not genuine."""
        raise NotImplementedError

    def authorization_response(self, approved):
        """(status, headers, body bytes) to answer the real-time request."""
        raise NotImplementedError
