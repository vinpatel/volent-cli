#!/usr/bin/env python3
"""Provisioning for one person's twin buyer: renders the four agent manifests
and applies them to that person's own volary (one volary per person: agents on
one volary are not isolated from each other). Standard library only.

    python3 -I fleet.py provision < plan.json
    python3 -I fleet.py stop-buyer < plan.json      # part of the freeze: delete the buyer agent

The plan arrives on stdin, never on a command line, because it carries the
volary token and the agents' desk tokens. Nothing is written to disk.
Plan fields: volary, token, twin, desk_host, models {config: document},
prices [..], secrets {"<twin>_<role>_token": value} (one per role), budgets
(optional), crons (optional).

Only the twin's own agents (<twin>-profile, -shopper, -buyer, -watcher) are
deleted and re-posted; other agents on the volary are left alone (the AEOrank
merge-into-shared-volary rule). Each desk token is bound to the desk host only,
so the gate adds it on that host and nowhere else, and the agents' only tool
host is the desk: the volary's egress for this twin is the desk plus the model
host, nothing else.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROLES = ["profile", "shopper", "buyer", "watcher"]
HAIKU = ("claude-haiku-5-5", 0.10, 0.50)     # USD per MTok, as in product-fleets; check before go-live
MODEL_CONFIGS = {"twin-fast": HAIKU[0]}
CRONS = {"profile": "20 7 * * *", "shopper": "5 */6 * * *", "buyer": "*/15 * * * *", "watcher": "35 * * * *"}


def render(role, twin, desk_host, cron):
    with open(os.path.join(HERE, "agents", role + ".agent.yaml")) as f:
        t = f.read()
    for k, v in {"{{T}}": twin, "{{DESK_HOST}}": desk_host, "{{CRON}}": cron}.items():
        t = t.replace(k, v)
    assert "{{" not in t, "unfilled placeholder in %s" % role
    return t


def default_budgets(twin):
    return {"volary": {"usd": 1, "period": "day"},
            "agents": {"%s-%s" % (twin, r): {"usd": 0.25, "period": "day"} for r in ROLES}}


class Volary:
    def __init__(self, base, token):
        self.base, self.token = base.rstrip("/"), token

    def call(self, method, path, body=None, ctype="application/json", idem=True):
        h = {"Authorization": "Bearer " + self.token}
        data = None
        if body is not None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            h["Content-Type"] = ctype
        if method not in ("GET", "HEAD") and idem:
            h["Idempotency-Key"] = "twin-%d-%s" % (time.time_ns(), os.urandom(3).hex())
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"text": raw.decode(errors="replace")[:300]}


def provision(v, plan, say=print):
    def must(r, what):
        st, b = r
        if st not in (200, 201):
            raise SystemExit("refused: %s (HTTP %s %s)" % (what, st, str(b.get("code") or b.get("error") or "")[:80]))
        return b

    twin, host = plan["twin"], plan["desk_host"]
    want = {"%s_%s_token" % (twin, r) for r in ROLES}
    if set(plan["secrets"]) != want or len(set(plan["secrets"].values())) != len(ROLES):
        raise SystemExit("secrets must be exactly one distinct desk token per role: %s" % sorted(want))
    for name, val in plan["secrets"].items():
        must(v.call("PUT", "/v1/secrets/" + name, {"value": val, "hosts": [host.split(":")[0]]}, idem=False), "secret " + name)
        say("  secret %s bound to %s" % (name, host.split(":")[0]))
    for cfg, doc in plan["models"].items():
        must(v.call("PUT", "/v1/system/models/" + cfg, doc), "model " + cfg)
    must(v.call("PUT", "/v1/system/prices", {"prices": plan["prices"]}), "prices")
    must(v.call("PUT", "/v1/system/budgets", plan.get("budgets") or default_budgets(twin)), "budgets")
    crons = dict(CRONS, **(plan.get("crons") or {}))
    for role in ROLES:
        agent = "%s-%s" % (twin, role)
        v.call("DELETE", "/v1/agents/" + agent)
        must(v.call("POST", "/v1/agents", render(role, twin, host, crons[role]), ctype="application/yaml"), "agent " + agent)
        say("  agent %s, cron %s" % (agent, crons[role]))
    return crons


def stop_buyer(v, plan):
    st, _ = v.call("DELETE", "/v1/agents/%s-buyer" % plan["twin"])
    return st


if __name__ == "__main__":
    cmd = sys.argv[1:]
    if cmd not in (["provision"], ["stop-buyer"]):
        sys.exit("usage: python3 -I fleet.py provision|stop-buyer < plan.json")
    plan = json.load(sys.stdin)
    v = Volary(plan["volary"], plan["token"])
    if cmd == ["provision"]:
        provision(v, plan)
        print("provisioned")
    else:
        print("buyer deleted (HTTP %s)" % stop_buyer(v, plan))
