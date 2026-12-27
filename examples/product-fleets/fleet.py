#!/usr/bin/env python3
"""Shared provisioning for the product fleets: renders the agent manifests per
product and applies everything to one volary (vault secrets, model
configurations, prices, budgets, the digest, the agents). Standard library only.

Used by e2e.py (as a module) and by the go-live script:

    python3 -I fleet.py provision < plan.json

The plan arrives on stdin, never on a command line, because it carries the
volary token, the desk tokens and the model key. Nothing is written to disk.
Plan fields: volary, token, desk_host, products {id: {name, dir_host, dir_path}},
models {config: document}, prices [..], digest_time "HH:MM", secrets {name: value},
budgets (optional), crons (optional), skip_roles {product: [role]} (optional).
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROLES = ["prospector", "outreach", "followup", "marketing", "onboarding", "support", "reports", "sender"]
WRITER_ROLES = {"outreach", "followup", "marketing", "support"}
HAIKU = ("claude-haiku-5-5", 0.10, 0.50)     # USD per MTok, list price checked 2026-12-27
SONNET = ("claude-sonnet-5-5", 2.00, 10.00)
MODEL_CONFIGS = {"fleet-fast": HAIKU[0], "fleet-writer": SONNET[0]}


def production_crons(offset):
    """UTC schedules. `offset` (minutes, 0-14) spreads products apart."""
    o = offset
    q = ",".join(str(m + o) for m in (0, 15, 30, 45))
    return {"prospector": "%d 6 * * *" % (5 + o), "outreach": "%d 6 * * *" % (35 + o),
            "followup": "%d 6 * * *" % (50 + o), "marketing": "%d 7 * * *" % (15 + o),
            "onboarding": "%d */2 * * *" % (10 + o), "support": "%d,%d * * * *" % (o, 30 + o),
            "reports": "%d 8 * * *" % (30 + o), "sender": "%s * * * *" % q}


# Production runs per day per role, for the cost estimate (from production_crons).
RUNS_PER_DAY = {"prospector": 1, "outreach": 1, "followup": 1, "marketing": 1, "onboarding": 12,
                "support": 48, "reports": 1, "sender": 96}


def default_budgets(products):
    agents = {}
    for p in products:
        for r in ROLES:
            agents["%s-%s" % (p, r)] = {"usd": 0.40 if r in WRITER_ROLES else 0.15, "period": "day"}
    return {"volary": {"usd": 3, "period": "day"}, "agents": agents}


def render(role, product, name, desk_host, dir_host, dir_path, cron):
    t = open(os.path.join(HERE, "agents", role + ".agent.yaml")).read()
    for k, v in {"{{P}}": product, "{{PNAME}}": name, "{{DESK_HOST}}": desk_host, "{{DIR_HOST}}": dir_host,
                 "{{DIR_PATH}}": dir_path, "{{CRON}}": cron}.items():
        t = t.replace(k, v)
    assert "{{" not in t, "unfilled placeholder in %s" % role
    return t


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
            h["Idempotency-Key"] = "fleet-%d-%s" % (time.time_ns(), os.urandom(3).hex())
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                try:
                    return r.status, json.loads(raw) if raw else {}
                except ValueError:
                    return r.status, {"text": raw.decode(errors="replace")}
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"text": raw.decode(errors="replace")[:500]}


def provision(v, plan, say=print):
    """Apply the plan. Returns {agent: cron}. Raises SystemExit on the first refusal."""
    def must(r, what):
        st, b = r
        if st not in (200, 201):
            # never print a request body: it may hold a secret
            raise SystemExit("refused: %s (HTTP %s %s)" % (what, st, str(b.get("code") or b.get("error") or "")[:80]))
        return b

    products = plan["products"]
    for name, val in plan["secrets"].items():
        must(v.call("PUT", "/v1/secrets/" + name, {"value": val, "hosts": [plan["desk_host"].split(":")[0]]}, idem=False), "secret " + name)
        say("  secret %s bound to %s" % (name, plan["desk_host"].split(":")[0]))
    for cfg, doc in plan["models"].items():
        must(v.call("PUT", "/v1/system/models/" + cfg, doc), "model " + cfg)
        say("  model configuration %s -> %s" % (cfg, doc.get("model")))
    must(v.call("PUT", "/v1/system/prices", {"prices": plan["prices"]}), "prices")
    must(v.call("PUT", "/v1/system/budgets", plan.get("budgets") or default_budgets(products)), "budgets")
    must(v.call("PUT", "/v1/system/digest", {"enabled": True, "time": plan["digest_time"],
                                             "url": "https://%s/api/digest" % plan["desk_host"],
                                             "auth": {"secret": "fleet_digest_token", "header": "Authorization", "scheme": "Bearer"}}), "digest")
    say("  prices, budgets, daily digest at %s UTC to the desk" % plan["digest_time"])
    crons = {}
    for i, (pid, p) in enumerate(products.items()):
        pc = (plan.get("crons") or {}).get(pid) or production_crons(i * 2)
        for role in ROLES:
            if role in (plan.get("skip_roles") or {}).get(pid, []):
                continue
            agent = "%s-%s" % (pid, role)
            y = render(role, pid, p["name"], plan["desk_host"], p.get("dir_host") or "directory.invalid", p.get("dir_path", ""), pc[role])
            v.call("DELETE", "/v1/agents/" + agent)
            must(v.call("POST", "/v1/agents", y, ctype="application/yaml"), "agent " + agent)
            crons[agent] = pc[role]
            say("  agent %s, cron %s" % (agent, pc[role]))
    return crons


if __name__ == "__main__":
    if sys.argv[1:] != ["provision"]:
        sys.exit("usage: python3 -I fleet.py provision < plan.json")
    plan = json.load(sys.stdin)
    provision(Volary(plan["volary"], plan["token"]), plan)
    print("provisioned")
