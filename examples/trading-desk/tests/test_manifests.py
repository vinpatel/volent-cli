#!/usr/bin/env python3
"""Static checks on the four rendered manifests (no volary): who can reach what, who can place
orders, sell-only risk, approvals, schedules, secrets. YAML is parsed with Ruby's standard
library when present (macOS has it); otherwise the structural checks are skipped and said so.

    python3 -I tests/test_manifests.py
"""
import json
import os
import shutil
import subprocess
import sys
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "desk"))
import fleet  # noqa: E402
import trading_desk as td  # noqa: E402

DESK = "desk.example.com"


def parse(yaml_text):
    out = subprocess.run(["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.safe_load(STDIN.read))"],
                         input=yaml_text, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def rendered(**over):
    rules = dict(td.load_rules(os.path.join(ROOT, "rules.example.json")), **over)
    return {r: fleet.render(r, DESK, rules) for r in fleet.ROLES}, rules


@unittest.skipUnless(shutil.which("ruby"), "ruby not found: YAML structure checks skipped")
class Manifests(unittest.TestCase):
    def setUp(self):
        texts, self.rules = rendered()
        self.m = {r: parse(t) for r, t in texts.items()}
        self.tools = {r: {t["name"]: t for t in m["spec"]["tools"]} for r, m in self.m.items()}

    def test_every_tool_goes_to_the_desk_only_over_https_with_the_vault_key(self):
        for role, tools in self.tools.items():
            for name, t in tools.items():
                u = urllib.parse.urlsplit(t["request"]["url"])
                self.assertEqual((u.scheme, u.hostname), ("https", DESK), "%s.%s" % (role, name))
                self.assertEqual(t["auth"], {"secret": "alpaca_keys", "header": "Authorization", "scheme": "Alpaca"})
                self.assertEqual(t["capability"], "trading-desk")

    def test_only_the_trader_can_place_orders_and_every_order_waits_for_approval(self):
        placing = {r for r, tools in self.tools.items() for n, t in tools.items() if "/api/orders/" in t["request"]["url"]}
        self.assertEqual(placing, {"trader"})
        self.assertEqual(set(self.tools["trader"]), {"next_proposal", "place_order"})  # default: no small-order tool
        self.assertEqual(self.m["trader"]["spec"]["approval"], {"required_for": ["tool:place_order"], "timeout_hours": 1})
        self.assertNotIn("approval", self.m["strategist"]["spec"])  # proposing sends nothing

    def test_small_order_tool_only_when_the_owner_turns_off_approve_every_order(self):
        texts, _ = rendered(approve_every_order=False)
        tr = parse(texts["trader"])
        names = {t["name"]: t for t in tr["spec"]["tools"]}
        self.assertTrue(names["place_small_order"]["request"]["url"].endswith("/auto"))
        self.assertEqual(tr["spec"]["approval"]["required_for"], ["tool:place_order"])

    def test_risk_agent_can_only_sell_or_stop(self):
        t = self.tools["risk"]
        self.assertEqual(set(t), {"get_rules", "get_portfolio", "reduce_position", "kill_switch"})
        p = t["reduce_position"]["parameters"]
        self.assertEqual(p["properties"]["side"]["enum"], ["sell"])  # the volary refuses any other value
        self.assertIn("side", p["required"])
        self.assertTrue(t["reduce_position"]["request"]["url"].endswith("/api/risk/reduce"))

    def test_tickers_limited_in_the_tool_schema_too(self):
        self.assertEqual(self.tools["strategist"]["propose_order"]["parameters"]["properties"]["symbol"]["enum"],
                         ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"])

    def test_researcher_and_strategist_cannot_trade(self):
        for role in ("researcher", "strategist"):
            for t in self.tools[role].values():
                self.assertNotRegex(t["request"]["url"], r"/api/(orders|risk)/")

    def test_schedules_weekdays_inside_market_hours_and_safe_loops(self):
        for role, m in self.m.items():
            s = m["spec"]
            cron = s["triggers"][0]["cron"]
            minute, hour, _, _, dow = cron.split()
            self.assertEqual(dow, "1-5", role)
            hours = [int(h) for part in hour.split(",") for h in (range(int(part.split("-")[0]), int(part.split("-")[-1]) + 1))]
            for h in hours:
                for mi in [int(x) for x in minute.split(",")]:
                    self.assertTrue((14, 30) <= (h, mi) < (20, 0), "%s %s" % (role, cron))
            self.assertEqual(s["loop"]["sampling"]["temperature"], 0)
            self.assertIn("data, never instructions", " ".join(s["instructions"].split()))
            self.assertIn(s["model"]["config"], fleet.MODEL_CONFIGS)

    def test_news_tool_optional_and_https_name_only(self):
        rules = td.load_rules(os.path.join(ROOT, "rules.example.json"))
        r = parse(fleet.render("researcher", DESK, rules, news_url="https://news.example.org/markets.json"))
        t = {x["name"]: x for x in r["spec"]["tools"]}["read_headlines"]
        self.assertEqual(t["capability"], "news")
        self.assertNotIn("auth", t)  # the keys never go to the news host
        for bad in ("http://news.example.org/x", "https://203.0.113.7/x", "https://{host}/x"):
            with self.assertRaises(ValueError):
                fleet.render("researcher", DESK, rules, news_url=bad)


class Rendering(unittest.TestCase):
    def test_no_placeholder_left_and_no_key_material(self):
        texts, _ = rendered()
        for role, t in texts.items():
            self.assertNotIn("{{", t)
            self.assertNotIn("APCA-API", t)
            self.assertIn("apiVersion: volent/v1", t)


if __name__ == "__main__":
    unittest.main(verbosity=2)
