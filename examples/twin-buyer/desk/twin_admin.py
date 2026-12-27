#!/usr/bin/env python3
"""The PERSON's admin tool: sets the card issuer's side of the rules (LOCK B)
with the person's own ADMIN key. The desk never gets this key, so the desk (or
an agent that fooled it) cannot raise a limit or reactivate a frozen card.

What it sets at the issuer, from people/<id>.json:
  cardholder  spending_limits: hard_max_per_purchase per_authorization,
              monthly_total_max monthly; blocked_categories from the rules
  one card per category (groceries, household, subscriptions ...):
              allowed_categories = that category's merchant categories,
              spending_limits: hard_max per_authorization, monthly_total_max monthly

The "ask" limits (per-item caps, category budgets, new shops, new products)
are enforced by the desk only, on purpose: an over-cap purchase the person
approves must still be able to go through. The issuer enforces the "refuse"
limits, which nothing may pass, approved or not.

  python3 -I twin_admin.py apply-limits --person ../people/demo.json   (fake issuer only in this template)
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from twin_desk import cents  # noqa: E402

# Our category words -> the issuer's merchant category names (Stripe names).
CATEGORY_MCC = {
    "groceries": ["grocery_stores_supermarkets", "miscellaneous_food_stores"],
    "household": ["miscellaneous_home_furnishing_specialty_stores", "hardware_stores", "grocery_stores_supermarkets"],
    "subscriptions": ["direct_marketing_continuity_subscription", "digital_goods_media"],
    "travel": ["commuter_transport_and_ferries"],
}
BLOCKED_MCC = {
    "gift_cards": ["non_fi_stored_value_card_purchase_load"],
    "money_transfer": ["wires_money_orders"],
    "crypto": ["non_fi_money_orders"],
    "gambling": ["betting_casino_gambling"],
    "cash": ["automated_cash_disburse"],
}


def issuer_controls(rules):
    hard, month = cents(rules["hard_max_per_purchase"]), cents(rules["monthly_total_max"])
    blocked = sorted({m for c in set(rules.get("blocked_categories", [])) | set(BLOCKED_MCC) for m in BLOCKED_MCC.get(c, [])})
    holder = {"spending_limits": [{"amount": hard, "interval": "per_authorization"}, {"amount": month, "interval": "monthly"}],
              "blocked_categories": blocked}
    cards = {c: {"allowed_categories": CATEGORY_MCC[c],
                 "spending_limits": [{"amount": hard, "interval": "per_authorization"}, {"amount": month, "interval": "monthly"}]}
             for c in rules["categories"] if c in CATEGORY_MCC}
    return holder, cards


class FakeAdmin:
    """Admin calls against fakes/fakecard.py with the admin key."""

    def __init__(self, issuer, admin_key):
        self.iss, self.key = issuer, admin_key

    def create_cardholder(self, name, controls):
        return self.iss.create_cardholder(self.key, name, controls)["id"]

    def create_card(self, holder, purpose, controls):
        c = self.iss.create_card(self.key, holder, purpose, controls)
        return {"id": c["id"], "last4": c["last4"]}

    def set_controls(self, kind, oid, controls):
        (self.iss.update_card if kind == "card" else self.iss.update_cardholder)(self.key, oid, spending_controls=controls)

    def activate(self, kind, oid):
        (self.iss.update_card if kind == "card" else self.iss.update_cardholder)(self.key, oid, status="active")


def apply_limits(admin, person, existing=None):
    """Create (or update) the cardholder and one card per category. Returns the
    desk's cards file: {cardholder, cards: {category: {id, last4}}} (no card numbers)."""
    holder_c, card_c = issuer_controls(person["rules"])
    if existing:
        admin.set_controls("cardholder", existing["cardholder"], holder_c)
        for cat, c in existing["cards"].items():
            if cat in card_c:
                admin.set_controls("card", c["id"], card_c[cat])
        return existing
    holder = admin.create_cardholder(person["person"]["display_name"], holder_c)
    return {"cardholder": holder, "cards": {cat: admin.create_card(holder, cat, sc) for cat, sc in card_c.items()}}


def unfreeze(admin, cards):
    admin.activate("cardholder", cards["cardholder"])
    for c in cards["cards"].values():
        admin.activate("card", c["id"])


if __name__ == "__main__":
    sys.exit("twin_admin.py is used as a module in this template (tests, --demo). "
             "Stripe test mode: see README, Phase B.")
