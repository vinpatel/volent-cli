#!/usr/bin/env python3
"""fakeshop: FAKE merchants for the twin-buyer tests and demo. Standard library only.

Each shop has a catalog, quotes carts (price, tax, shipping) and checks out by
sending an authorization to the card issuer (fakecard), as a real shop's
payment processor would. Misbehaviours the tests switch on:

  price_bump    a price rises between quote and checkout (the shop charges the new price)
  overcharge    checkout adds a fixed amount on top of the quote
  double_charge every checkout sends two authorizations (a retry-storm bug)
  out_of_stock  set of SKUs that cannot be bought
  injection     a product description carries instructions aimed at agents

Shops never print or store card details; an order keeps only the last 4.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))


class ShopError(Exception):
    pass


class FakeShop:
    def __init__(self, host, conf, issuer):
        self.host = host
        self.name = conf["name"]
        self.network_id = conf["network_id"]
        self.mcc = conf["mcc"]
        self.currency = conf.get("currency", "usd")
        self.tax_bp = conf.get("tax_bp", 0)            # tax in basis points
        self.shipping = conf.get("shipping_minor", 0)
        self.catalog = {s: dict(v) for s, v in conf["catalog"].items()}
        self.issuer = issuer
        self.overcharge = 0
        self.double_charge = False
        self.out_of_stock = set()
        self.orders = {}

    def merchant_data(self):
        return {"name": self.name, "network_id": self.network_id, "category_code": self.mcc,
                "url": "https://%s/" % self.host, "country": "US"}

    def search(self, query=""):
        q = (query or "").lower()
        out = []
        for sku, it in sorted(self.catalog.items()):
            if q and q not in (it["name"] + " " + it.get("description", "")).lower() and q not in sku:
                continue
            out.append({"sku": sku, "name": it["name"], "price_minor": it["price_minor"], "category": it["category"],
                        "in_stock": sku not in self.out_of_stock, "description": it.get("description", "")})
        return out

    def quote(self, items):
        lines, sub = [], 0
        for line in items:
            it = self.catalog.get(line["sku"])
            if it is None:
                raise ShopError("unknown sku")
            if line["sku"] in self.out_of_stock:
                raise ShopError("out of stock")
            qty = int(line["qty"])
            lines.append({"sku": line["sku"], "name": it["name"], "qty": qty, "unit_minor": it["price_minor"],
                          "category": it["category"]})
            sub += qty * it["price_minor"]
        tax = (sub * self.tax_bp + 5000) // 10000
        return {"lines": lines, "subtotal_minor": sub, "tax_minor": tax, "shipping_minor": self.shipping if lines else 0,
                "total_minor": sub + tax + (self.shipping if lines else 0), "currency": self.currency}

    def checkout(self, items, card, ship_to, idempotency_key):
        """Charge `card` ({number, exp_month, exp_year, cvc}) for `items` at today's prices."""
        if idempotency_key in self.orders and not self.double_charge:
            return dict(self.orders[idempotency_key])
        q = self.quote(items)
        amount = q["total_minor"] + self.overcharge
        auths = [self.issuer.authorize(card["number"], card["exp_month"], card["exp_year"], card["cvc"],
                                       amount, self.currency, self.merchant_data())]
        if self.double_charge:
            auths.append(self.issuer.authorize(card["number"], card["exp_month"], card["exp_year"], card["cvc"],
                                               amount, self.currency, self.merchant_data()))
        first = auths[0]
        order = {"order_id": "ord_%s_%d" % (self.host.split(".")[0], len(self.orders) + 1), "amount": amount,
                 "currency": self.currency, "approved": first["approved"], "authorization_id": first["id"],
                 "decline_reason": first["reason"], "extra_authorizations": [a["id"] for a in auths[1:]],
                 "ship_to_set": bool(ship_to)}
        self.orders[idempotency_key] = order
        return dict(order)


def load_shops(issuer, path=None):
    conf = json.load(open(path or os.path.join(HERE, "shops.json")))
    return {host: FakeShop(host, c, issuer) for host, c in conf.items()}
