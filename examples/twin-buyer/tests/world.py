"""Test harness: one synthetic person, the fake issuer, the fake shops and a
desk, all in this process. FAKE money only; no network."""
import copy
import json
import os
import secrets
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(ROOT, "desk"))
sys.path.insert(0, ROOT)

import twin_desk as td  # noqa: E402
import twin_admin  # noqa: E402
from rails.fakecard import FakeCardRail  # noqa: E402
from fakes.fakecard import FakeIssuer  # noqa: E402
from fakes.fakeshop import load_shops  # noqa: E402

PERSON = json.load(open(os.path.join(ROOT, "people", "demo.json")))


def env():
    e = {"TWIN_TOKEN_" + r.upper(): "tok-%s-%s" % (r, secrets.token_hex(12)) for r in td.ROLES}
    e.update(TWIN_ADMIN_TOKEN="admin-" + secrets.token_hex(16), TWIN_LINK_SECRET="link-" + secrets.token_hex(16),
             TWIN_RECEIPT_KEY=secrets.token_hex(32), TWIN_ISSUER_KEY="pay_" + secrets.token_hex(12),
             TWIN_ISSUER_WEBHOOK_SECRET="whsec_" + secrets.token_hex(12), FAKECARD_ADMIN_KEY="adm_" + secrets.token_hex(12))
    return e


class World:
    def __init__(self, webhook_timeout=2.0, person=None):
        self.env = env()
        self.person = copy.deepcopy(person or PERSON)
        self.data = tempfile.mkdtemp(prefix="twin-desk-test-")
        self.issuer = FakeIssuer(self.env["FAKECARD_ADMIN_KEY"], self.env["TWIN_ISSUER_KEY"],
                                 self.env["TWIN_ISSUER_WEBHOOK_SECRET"], webhook=self._hook, webhook_timeout=webhook_timeout)
        self.admin = twin_admin.FakeAdmin(self.issuer, self.env["FAKECARD_ADMIN_KEY"])
        self.cards = twin_admin.apply_limits(self.admin, self.person)
        self.shops = load_shops(self.issuer)
        self.rail = FakeCardRail(self.issuer, self.env["TWIN_ISSUER_KEY"], self.env["TWIN_ISSUER_WEBHOOK_SECRET"])
        self.clock = td.Clock()
        self.desk = td.TwinDesk(self.data, self.person, self.cards, self.rail, self.shops, self.env, clock=self.clock,
                                public_url="https://desk.test")

    def _hook(self, headers, body):
        code, _, b = self.desk.authorization_request(headers, body)
        return code, b

    def card(self, category):
        return self.cards["cards"][category]["id"]

    def propose(self, merchant, sku, qty=1, **extra):
        a = dict(merchant=merchant, items=[{"sku": sku, "qty": qty}], **extra)
        code, out = self.desk.cart_propose("shopper", a)
        assert code == 201, out
        return out

    def buy(self, intent_id):
        try:
            return self.desk.purchase_buy("buyer", {"intent_id": intent_id})
        except td.Refused as e:
            return e.code, e.body

    def approve(self, intent_id, decision="approve"):
        it = self.desk.s["intents"][intent_id]
        return self.desk.decide(it["approval_id"], decision, "person", "test")

    def intent(self, intent_id):
        return self.desk.s["intents"][intent_id]

    def approved_auths(self):
        return [a for a in self.issuer.authorizations if a["approved"]]

    def pan(self, category):
        return self.issuer.card_details(self.env["TWIN_ISSUER_KEY"], self.card(category))
