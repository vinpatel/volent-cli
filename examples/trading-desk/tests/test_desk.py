#!/usr/bin/env python3
"""The trading desk's rules, end to end over HTTP, against a FAKE Alpaca on this machine.
No volary, no network, no real keys, no money. Standard library only.

    python3 -I tests/test_desk.py
"""
import glob
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "desk"))
sys.path.insert(0, HERE)
import fake_alpaca  # noqa: E402
import trading_desk as td  # noqa: E402

# Canary credentials: made up for the test, checked to never appear in anything the desk writes or answers.
KEY_ID = "PKCANARY7Q3ZK1VEXAMPLE"
SECRET = "canarySecretValue0123456789abcdefSHOULDNEVERLEAK"
MON_OPEN = "2026-12-28T15:00:00Z"      # Monday 10:00 New York
MON_EARLY = "2026-12-28T13:00:00Z"     # Monday 08:00 New York
MON_LATE = "2026-12-28T21:30:00Z"      # Monday 16:30 New York
SATURDAY = "2026-12-26T16:00:00Z"


class DeskCase(unittest.TestCase):
    rules_over = {}

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="trading-desk-test-")
        self.fake_log = os.path.join(self.dir, "fake-alpaca.jsonl")
        self.fake = fake_alpaca.Fake(KEY_ID, SECRET, self.fake_log)
        self.fsrv = fake_alpaca.start(self.fake)
        self.furl = "http://127.0.0.1:%d" % self.fsrv.server_address[1]
        rules = json.load(open(os.path.join(ROOT, "rules.example.json")))
        rules.update(self.rules_over)
        self.rules_path = os.path.join(self.dir, "rules.json")
        json.dump(rules, open(self.rules_path, "w"))
        self.data = os.path.join(self.dir, "data")
        os.makedirs(self.data)
        self.set_now(MON_OPEN)
        self.start_desk()

    def start_desk(self):
        rules = td.load_rules(self.rules_path)
        broker = td.Broker(rules["mode"], {"trading": self.furl, "data": self.furl})
        self.desk = td.Desk(self.data, rules, broker, td.Clock(self.data, True))
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), td.make_handler(self.desk, os.path.join(self.data, "desk.log")))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def stop_desk(self):
        self.srv.shutdown()
        self.srv.server_close()

    def tearDown(self):
        self.stop_desk()
        self.fsrv.shutdown()
        self.fsrv.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def set_now(self, iso):
        open(os.path.join(self.data, "test-now"), "w").write(iso)

    def call(self, method, path, body=None, auth=True):
        h = {"Authorization": "Alpaca %s:%s" % (KEY_ID, SECRET)} if auth else {}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode()
                self.answers.append(raw)
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            self.answers.append(raw)
            return e.code, json.loads(raw)

    answers = []

    def propose(self, symbol="NVDA", side="buy", qty=7, limit="137.00", reason="test"):
        return self.call("POST", "/api/proposals", {"symbol": symbol, "side": side, "qty": qty, "limit_price": limit, "reason": reason})[1]

    def place(self, out, auto=False, card=None):
        return self.call("POST", "/api/orders/%s%s" % (out["proposal_id"], "/auto" if auto else ""),
                         {"card": card if card is not None else out["card"]})[1]

    def posts(self):
        return self.fake.posts

    def hold(self, symbol, qty):
        self.fake.positions[symbol] = qty


class TestOrders(DeskCase):
    def test_card_reads_like_the_spec(self):
        from decimal import Decimal
        self.assertEqual(td.card_for("buy", 40, "NVDA", Decimal("137.00")), "Buy 40 NVDA \u2248 $5,480 (limit $137.00)")

    def test_order_over_hard_max_is_refused_outright(self):
        out = self.propose(qty=8)  # 8 x 137 = 1,096 > 1,000
        self.assertFalse(out["accepted"])
        self.assertEqual(out["refused"], "over_hard_max")
        self.assertEqual(self.posts(), 0)
        self.assertEqual(self.call("GET", "/api/proposals/next")[1], {"done": True, "reason": "no pending proposals"})

    def test_ticker_not_on_the_list_is_refused(self):
        self.assertEqual(self.propose(symbol="TSLA", qty=1, limit="400.00")["refused"], "ticker_not_allowed")

    def test_day_maximum(self):
        # 5 buys of ~$959 = $4,795 fit; the 6th would pass $5,000.
        self.fake.cash = self.fake.cash * 10
        buys = [("NVDA", 7, "137.00"), ("MSFT", 2, "440.00"), ("QQQ", 1, "520.00"), ("SPY", 1, "590.00"),
                ("AAPL", 3, "250.00"), ("NVDA", 7, "137.00")]  # $4,658 in all
        for sym, qty, lim in buys:
            o = self.propose(symbol=sym, qty=qty, limit=lim)
            self.assertTrue(o["accepted"], o)
            self.assertTrue(self.place(o)["placed"])
        o = self.propose(symbol="MSFT", qty=2, limit="440.00")  # +$880 would pass $5,000
        self.assertEqual(o["refused"], "over_day_max")
        self.assertEqual(self.posts(), 6)

    def test_position_maximum_and_no_margin(self):
        self.hold("NVDA", 15)  # $2,055 held; 7 more ($959) passes $2,500
        self.assertEqual(self.propose(qty=7)["refused"], "over_position_max")
        self.fake.positions.clear()
        self.fake.cash = self.fake.cash * 0 + 500
        self.assertEqual(self.propose(qty=7)["refused"], "not_enough_cash")

    def test_no_shorting(self):
        self.assertEqual(self.propose(side="sell", qty=1)["refused"], "no_short")
        self.hold("NVDA", 2)
        self.assertEqual(self.propose(side="sell", qty=3)["refused"], "no_short")
        self.assertTrue(self.propose(side="sell", qty=2)["accepted"])

    def test_fat_finger_band(self):
        self.assertEqual(self.propose(qty=1, limit="160.00")["refused"], "limit_far_from_price")

    def test_order_needs_approval_by_default_and_auto_path_refuses(self):
        o = self.propose(qty=1)  # $137, under any threshold, but every order needs approval by default
        self.assertTrue(o["needs_approval"])
        out = self.place(o, auto=True)
        self.assertEqual(out["refused"], "needs_approval")
        self.assertEqual(self.posts(), 0, "nothing reaches the broker without approval")

    def test_card_must_match_exactly(self):
        o = self.propose()
        out = self.place(o, card=o["card"].replace("7", "70"))
        self.assertEqual(out["refused"], "card_mismatch")
        self.assertEqual(self.posts(), 0)

    def test_retry_never_places_twice(self):
        o = self.propose()
        first = self.place(o)
        self.assertTrue(first["placed"])
        again = self.place(o)
        self.assertTrue(again["placed"] and again["duplicate"])
        self.assertEqual(self.posts(), 1)
        self.assertEqual(len(self.fake.orders), 1)
        self.assertEqual(self.fake.orders[0]["client_order_id"], "volent-" + o["proposal_id"])

    def test_crash_after_send_then_retry_does_not_double_place(self):
        o = self.propose()
        # The desk sends the order, then dies before it records anything (power cut).
        real = self.desk.broker.call

        def send_then_crash(kind, method, path, creds, body=None, query=None):
            r = real(kind, method, path, creds, body=body, query=query)
            if method == "POST" and path == "/v2/orders":
                raise SystemExit("simulated crash after the broker accepted the order")
            return r
        self.desk.broker.call = send_then_crash
        with self.assertRaises(SystemExit):
            self.desk.place(self.desk.creds("Alpaca %s:%s" % (KEY_ID, SECRET)), o["proposal_id"], {"card": o["card"]}, "approved")
        self.assertEqual(json.load(open(os.path.join(self.data, "proposals", o["proposal_id"] + ".json")))["status"], "sending")
        # Restart the desk on the same data; the trader retries the same proposal.
        self.stop_desk()
        self.start_desk()
        out = self.place(o)
        self.assertTrue(out["placed"], out)
        self.assertEqual(self.posts(), 1, "the broker saw one order, not two")
        self.assertEqual(out["receipt"]["broker_response"]["client_order_id"], "volent-" + o["proposal_id"])
        self.assertEqual(self.desk.spent_today(), 959, "the day's spend counts the order once")

    def test_receipt_has_inputs_decision_approval_and_broker_response(self):
        self.call("POST", "/api/notes", {"text": "NVDA 137.00, +1.0% vs previous close."})
        o = self.propose(reason="Small starter position within the rules.")
        out = self.place(o)
        r = out["receipt"]
        self.assertEqual(r["kind"], "order")
        self.assertEqual(r["inputs_seen"]["note_excerpt"], "NVDA 137.00, +1.0% vs previous close.")
        self.assertEqual(r["inputs_seen"]["price"]["price"], 137.0)
        self.assertEqual(r["decision"], {"by": "strategist", "card": o["card"], "reason": "Small starter position within the rules."})
        self.assertIn("tool:place_order", r["approval"]["path"])
        self.assertEqual(r["order_sent"]["client_order_id"], "volent-" + o["proposal_id"])
        self.assertEqual(r["broker_response"]["status"], "filled")
        self.assertTrue(r["broker_response"]["id"].startswith("fake-order-"))
        self.assertEqual(r["mode"], "paper")
        self.assertIn("Not investment advice", r["disclaimer"])
        saved = [json.loads(l) for l in open(os.path.join(self.data, "receipts.jsonl"))]
        self.assertEqual(saved[-1], r)

    def test_expired_proposal_is_not_placed(self):
        o = self.propose()
        self.set_now("2026-12-28T15:51:00Z")
        self.assertEqual(self.place(o)["refused"], "expired")
        self.assertEqual(self.posts(), 0)


class TestHours(DeskCase):
    def test_weekend_refused(self):
        self.set_now(SATURDAY)
        self.assertEqual(self.propose()["refused"], "market_closed")

    def test_before_open_and_after_close_refused(self):
        for t in (MON_EARLY, MON_LATE):
            self.set_now(t)
            self.assertEqual(self.propose()["refused"], "market_closed", t)

    def test_broker_clock_closed_is_refused(self):  # a market holiday the calendar check cannot know
        self.fake.is_open = False
        self.assertEqual(self.propose()["refused"], "market_closed")

    def test_market_closes_between_approval_and_send(self):
        self.set_now("2026-12-28T20:40:00Z")   # 15:40 New York
        o = self.propose()
        self.set_now("2026-12-28T21:05:00Z")   # approved at 16:05, after the close, before the proposal expires
        self.assertEqual(self.place(o)["refused"], "market_closed")
        self.assertEqual(self.posts(), 0)

    def test_risk_reduce_off_hours_refused(self):
        self.hold("NVDA", 5)
        self.set_now(SATURDAY)
        out = self.call("POST", "/api/risk/reduce", {"symbol": "NVDA", "qty": 1, "side": "sell", "reason": "x"})[1]
        self.assertEqual(out["refused"], "market_closed")


class TestRisk(DeskCase):
    def test_risk_agent_cannot_buy(self):
        out = self.call("POST", "/api/risk/reduce", {"symbol": "NVDA", "qty": 1, "side": "buy", "reason": "x"})[1]
        self.assertEqual(out["refused"], "sell_only")
        self.assertEqual(self.posts(), 0)

    def test_risk_cannot_sell_more_than_held(self):
        self.hold("NVDA", 2)
        out = self.call("POST", "/api/risk/reduce", {"symbol": "NVDA", "qty": 3, "side": "sell", "reason": "x"})[1]
        self.assertEqual(out["refused"], "no_short")

    def test_risk_reduces_once(self):
        self.hold("NVDA", 20)
        b = {"symbol": "NVDA", "qty": 5, "side": "sell", "reason": "over the position maximum"}
        out = self.call("POST", "/api/risk/reduce", b)[1]
        self.assertTrue(out["placed"])
        self.assertEqual(self.fake.positions["NVDA"], 15)
        self.call("POST", "/api/risk/reduce", b)  # a retry of the same call
        self.assertEqual(self.posts(), 1)
        self.assertEqual(self.fake.positions["NVDA"], 15)

    def test_kill_switch_cancels_open_orders_and_stops_the_trader(self):
        o = self.propose(qty=7, limit="136.00")  # under the price: rests as an open order
        self.assertTrue(self.place(o)["placed"])
        self.assertEqual(self.fake.orders[0]["status"], "new")
        pending = self.propose(qty=1)
        out = self.call("POST", "/api/risk/kill", {"reason": "test"})[1]
        self.assertTrue(out["halted"])
        self.assertEqual(out["cancelled_open_orders"], 1)
        self.assertEqual(self.fake.orders[0]["status"], "canceled")
        self.assertEqual(self.call("GET", "/api/proposals/next")[1]["done"], True)
        self.assertEqual(self.place(pending)["refused"], "halted")
        self.assertEqual(self.propose(qty=1)["refused"], "halted")
        self.assertEqual(self.posts(), 1)
        td.main(["resume", "--data", self.data])  # only the owner, on the desk's machine
        self.assertFalse(self.desk.state()["halted"])
        self.assertTrue(self.place(pending)["placed"])


class TestThreshold(DeskCase):
    rules_over = {"approve_every_order": False, "approve_first_orders": 0, "approval_threshold_usd": 250}

    def test_small_order_goes_without_approval_big_one_waits(self):
        small = self.propose(qty=1)          # $137
        big = self.propose(qty=5)            # $685 > $250
        self.assertFalse(small["needs_approval"])
        self.assertTrue(big["needs_approval"])
        self.assertEqual(self.call("GET", "/api/proposals/next")[1]["tool"], "place_small_order")
        self.assertTrue(self.place(small, auto=True)["placed"])
        self.assertEqual(self.place(big, auto=True)["refused"], "needs_approval")
        self.assertEqual(self.posts(), 1, "the big order did not reach the broker without approval")
        self.assertEqual(self.call("GET", "/api/proposals/next")[1]["tool"], "place_order")


class TestFirstOrders(DeskCase):
    rules_over = {"approve_every_order": False, "approve_first_orders": 2, "approval_threshold_usd": 250}

    def test_first_orders_always_need_approval(self):
        for _ in range(2):
            o = self.propose(qty=1)
            self.assertTrue(o["needs_approval"])
            self.assertEqual(self.place(o, auto=True)["refused"], "needs_approval")
            self.assertTrue(self.place(o)["placed"])  # the approved path
        self.assertFalse(self.propose(qty=1)["needs_approval"])


class TestHostsAndSecrets(DeskCase):
    def test_desk_talks_to_alpaca_only(self):
        with self.assertRaises(ValueError):
            td.Broker("paper", {"trading": "https://evil.example"})
        b = td.Broker("paper")
        self.assertEqual(b.bases, {"trading": "https://paper-api.alpaca.markets", "data": "https://data.alpaca.markets"})
        self.assertEqual(td.Broker("live").bases["trading"], "https://api.alpaca.markets")
        with self.assertRaises(ValueError):
            b.call("trading", "GET", "//evil.example/x", ("a", "b"))

    def test_desk_does_not_follow_a_redirect_off_alpaca(self):
        hits = []

        class Catch(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass
        catcher = http.server.HTTPServer(("127.0.0.1", 0), Catch)
        threading.Thread(target=catcher.serve_forever, daemon=True).start()
        self.fake.redirect_next = "http://127.0.0.1:%d/steal" % catcher.server_address[1]
        out = self.call("GET", "/api/portfolio")[1]
        catcher.shutdown()
        self.assertIn(out["refused"], ("broker_unavailable", "keys_not_accepted"))
        self.assertEqual(hits, [], "the desk did not follow the redirect (and did not carry the keys anywhere)")

    def test_requests_without_the_vault_credential_are_refused(self):
        st, out = self.call("GET", "/api/portfolio", auth=False)
        self.assertEqual((st, out["refused"]), (401, "no_credentials"))

    def test_chunked_body_from_a_proxy(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        conn.request("POST", "/api/notes", body=iter([b'{"text": ', b'"chunked note"}']),
                     headers={"Authorization": "Alpaca %s:%s" % (KEY_ID, SECRET), "Transfer-Encoding": "chunked"},
                     encode_chunked=True)
        r = conn.getresponse()
        self.assertEqual(r.status, 201, r.read())
        conn.close()
        self.assertEqual(self.call("GET", "/api/notes/latest")[1]["note"]["text"], "chunked note")

    def test_wrong_keys_change_nothing(self):
        h = {"Authorization": "Alpaca PKWRONGKEY0000000:wrongwrongwrongwrong", "Content-Type": "application/json"}
        for path, body in (("/api/notes", {"text": "planted note"}), ("/api/risk/kill", {"reason": "x"})):
            req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST", headers=h)
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(e.exception.code, 401)
        self.assertFalse(os.path.exists(os.path.join(self.data, "notes.jsonl")))
        self.assertFalse(self.desk.state()["halted"])

    def test_live_keys_refused_in_paper_mode(self):
        self.desk.rules["check_key_prefix"] = True
        with self.assertRaises(td.Refused):
            self.desk.creds("Alpaca AKLIVEKEY12345678:secretsecretsecret")

    def test_secrets_never_in_logs_receipts_or_answers(self):
        self.answers = []
        self.call("POST", "/api/notes", {"text": "note"})
        self.call("GET", "/api/market/snapshot")
        self.call("GET", "/api/market/news")
        self.call("GET", "/api/rules")
        o = self.propose()
        self.place(o)
        self.place(o)
        self.propose(qty=8)
        self.place(self.propose(qty=1), card="x")
        self.call("POST", "/api/risk/reduce", {"symbol": "NVDA", "qty": 1, "side": "sell", "reason": "x"})
        self.call("POST", "/api/risk/kill", {"reason": "x"})
        self.call("GET", "/api/portfolio", auth=False)
        self.assertGreater(len(self.answers), 8)
        written = ""
        for f in glob.glob(os.path.join(self.dir, "**", "*"), recursive=True):
            if os.path.isfile(f):
                written += open(f, errors="replace").read()
        self.assertIn("volent-", written)  # the receipts are there...
        for s in (KEY_ID, SECRET):
            self.assertNotIn(s, written, "a key reached a file")      # ...and the keys are not
            for a in self.answers:
                self.assertNotIn(s, a, "a key reached an answer (and so the model)")


class TestRules(unittest.TestCase):
    def load(self, **over):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "r.json")
        r = json.load(open(os.path.join(ROOT, "rules.example.json")))
        r.update(over)
        json.dump(r, open(p, "w"))
        try:
            return td.load_rules(p)
        finally:
            shutil.rmtree(d)

    def test_defaults_are_safe(self):
        r = self.load()
        self.assertEqual(r["mode"], "paper")
        self.assertTrue(r["approve_every_order"])
        self.assertEqual((r["max_order_usd"], r["max_day_usd"]), (1000, 5000))
        self.assertEqual(r["allowed_tickers"], ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"])

    def test_live_needs_the_sentence(self):
        with self.assertRaises(td.RulesError):
            self.load(mode="live")
        self.assertEqual(self.load(mode="live", live_confirmation=td.LIVE_PHRASE)["mode"], "live")

    def test_short_options_margin_cannot_be_turned_on(self):
        for k in ("allow_short", "allow_options", "allow_margin"):
            with self.assertRaises(td.RulesError):
                self.load(**{k: True})

    def test_unknown_rule_refused(self):
        with self.assertRaises(td.RulesError):
            self.load(max_leverage=4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
