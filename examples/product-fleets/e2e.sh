#!/usr/bin/env bash
# VOLENT product fleets, end to end, with nothing real: two fleets (Optoutly and AEOrank), eight
# agents each, on one proof volary. They find SYNTHETIC business prospects on a local fixture
# directory, draft outreach, follow-ups, posts, onboarding emails, support replies, weekly reports
# and renewal reminders, and the desk sends an email (through a FAKE Resend) only after a stand-in
# person approves that exact email. Signed Stripe events for SYNTHETIC customers drive onboarding,
# reports and renewals; signed inbound emails drive replies, unsubscribes and support. The volary's
# digest reaches the desk, which emails the shared scoreboard. The signed run record is verified.
#
#   VOLENT_PROOF_IMAGE=/path/to/volent.raw ./e2e.sh [--keep]
#
# Needs: a VOLENT image (.raw), python3, curl, Go (or prebuilt tools/bin).
#
# What is real and what is not:
#   - The volary, its egress gate, vault, budgets, ledger, digest and signed record are real.
#   - The model is the scripted test model (no key, no cost; token counts are bytes/4 estimates).
#   - Resend is ../sales-engine/fake_resend.py on this machine, with a random key made for the run.
#     No email leaves this machine; the .example addresses cannot receive mail anyway.
#   - Prospects and customers are made up; Stripe events are synthetic and test mode.
#   - The fleet desk (desk/fleet_desk.py) is the real program, on this machine, with a test clock.
set -u
set -o pipefail
: "${VOLENT_RIG_PORT:=18476}"; export VOLENT_RIG_PORT     # the fixture pages' canonical URLs use 18476
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/../lib/common.sh"
parse_common_args "$@"
[ "$MODEL_MODE" = mock ] || fail "this example runs with the scripted model only (no real email path in the test)"
need curl; need python3
build_tools

DESK_PORT="${FLEET_DESK_PORT:-4191}"; RESEND_PORT="${FAKE_RESEND_PORT:-4192}"; SITE_PORT="${FIXTURE_SITE_PORT:-4193}"
export FIXTURE_SITE_PORT="$SITE_PORT"
DESK=fleet-desk.proof.test; DIR=directory.proof.test

if [ -z "${VOLENT_URL:-}" ]; then
  [ -r "${VOLENT_PROOF_IMAGE:-}" ] || fail "set VOLENT_PROOF_IMAGE to a VOLENT image (.raw)"
  "$EX_LIB/proof-volary.sh" status >/dev/null 2>&1 || "$EX_LIB/proof-volary.sh" up || fail "could not boot the proof volary"
  NODE="$("$EX_LIB/proof-volary.sh" node-dir)"; BASE="http://127.0.0.1:$(cat "$NODE/port")"; TOKEN_FILE="$NODE/api-token"
  TARGET="proof volary"; IMAGE_SHA="$(cat "$NODE/image-sha256" 2>/dev/null)"
else resolve_target; fi
RUN_DIR="$HERE/runs/$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN_DIR"
PIDS=""
cleanup_fleet() { for p in $PIDS; do kill "$p" 2>/dev/null; done; cleanup_common; }
trap cleanup_fleet EXIT
step "Volary"; check_health

step "Throwaway secrets (nothing real)"
S="$RUN_DIR/secrets"; mkdir -p "$S"; chmod 700 "$S"
for t in admin digest link resend optoutly_agent aeorank_agent; do head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$S/$t"; chmod 600 "$S/$t"; done
for t in optoutly_resend_wh aeorank_resend_wh optoutly_stripe aeorank_stripe optoutly_usage aeorank_usage; do
  printf 'whsec_%s' "$(head -c 24 /dev/urandom | base64 | tr -d '\n')" > "$S/$t"; chmod 600 "$S/$t"; done

step "Fixture directory, fake Resend, fleet desk (test clock on; Optoutly outreach cap 2 so the cap shows)"
python3 -I -m http.server "$SITE_PORT" --bind 127.0.0.1 --directory "$HERE/fixture-site" > "$RUN_DIR/fixture-site.log" 2>&1 &
PIDS="$PIDS $!"
python3 -I "$HERE/../sales-engine/fake_resend.py" --port "$RESEND_PORT" --key-files "$S/resend" --log "$RUN_DIR/fake-resend.jsonl" > "$RUN_DIR/fake-resend.err" 2>&1 &
PIDS="$PIDS $!"
python3 -I - "$HERE" "$RUN_DIR/desk-config.json" "$VOLENT_RIG_PORT" "$SITE_PORT" "$DESK_PORT" "$RESEND_PORT" <<'PY'
import json, os, sys
here, dst, rig, site, desk, resend = sys.argv[1:]
c = json.load(open(os.path.join(here, "desk.example.json")))
c["products"] = {k: os.path.join(here, v) for k, v in c["products"].items()}
c.update(public_url="http://127.0.0.1:%s" % desk, digest_to="vin@digest.example", digest_from="VOLENT fleets <fleets@outreach.example>",
         resend_base="http://127.0.0.1:%s" % resend, count_test_mode=True,
         source_rewrite={"https://directory.proof.test:%s" % rig: "http://127.0.0.1:%s" % site})
ov = {}
for p, cap in (("optoutly", 2), ("aeorank", 5)):
    ov[p] = {"prospecting": {"source_hosts": ["directory.proof.test"]}, "stripe": {"product_ids": ["prod_sim_" + p]},
             "caps": {"outreach_per_day": cap, "customer_per_day": 50},
             "sender": {"outreach_from": "Vin Patel <vin@outreach.example>", "outreach_reply_to": "vin@outreach.example",
                        "unsubscribe_mailto": "unsubscribe@outreach.example",
                        "postal_address": "VOLENT (test), 1 Example Street, Testville, TS 00000"}}
ov["optoutly"]["support"] = {"addresses": ["support@optoutly.example"]}
ov["optoutly"]["sender"].update({"customer_from": "Optoutly <support@optoutly.example>", "customer_reply_to": "support@optoutly.example"})
ov["aeorank"]["support"] = {"addresses": ["hello@aeorank.example"]}
ov["aeorank"]["sender"].update({"customer_from": "AEOrank <hello@aeorank.example>", "customer_reply_to": "hello@aeorank.example"})
c["product_overrides"] = ov
json.dump(c, open(dst, "w"), indent=1)
PY
step "Rig: TLS + HTTP/2 front for the desk and the fixture directory, and the scripted model"
RIG_NAMES="llm.proof.test,$DESK,$DIR"
"$EX_BIN/proofrig" -listen "127.0.0.1:$RIG_PORT" -certdir "$RUN_DIR/rig" -names "$RIG_NAMES" \
  -proxy "$DESK=http://127.0.0.1:$DESK_PORT,$DIR=http://127.0.0.1:$SITE_PORT" \
  -scripts "$HERE/script.json" -log "$RUN_DIR/rig.log" > "$RUN_DIR/rig.err" 2>&1 &
RIG_PID=$!
for _ in $(seq 1 40); do [ -s "$RUN_DIR/rig/ca.pem" ] && break; sleep 0.25; done
kill -0 "$RIG_PID" 2>/dev/null || fail "proofrig did not start: $(cat "$RUN_DIR/rig.err")"
FLEET_DESK_ADMIN_TOKEN="$(cat "$S/admin")" FLEET_DESK_DIGEST_TOKEN="$(cat "$S/digest")" FLEET_DESK_LINK_SECRET="$(cat "$S/link")" \
FLEET_DESK_RESEND_KEY="$(cat "$S/resend")" \
FLEET_OPTOUTLY_AGENT_TOKEN="$(cat "$S/optoutly_agent")" FLEET_AEORANK_AGENT_TOKEN="$(cat "$S/aeorank_agent")" \
FLEET_OPTOUTLY_RESEND_WEBHOOK_SECRET="$(cat "$S/optoutly_resend_wh")" FLEET_AEORANK_RESEND_WEBHOOK_SECRET="$(cat "$S/aeorank_resend_wh")" \
FLEET_OPTOUTLY_STRIPE_WEBHOOK_SECRET="$(cat "$S/optoutly_stripe")" FLEET_AEORANK_STRIPE_WEBHOOK_SECRET="$(cat "$S/aeorank_stripe")" \
FLEET_OPTOUTLY_USAGE_HOOK_SECRET="$(cat "$S/optoutly_usage")" FLEET_AEORANK_USAGE_HOOK_SECRET="$(cat "$S/aeorank_usage")" \
  python3 -I "$HERE/desk/fleet_desk.py" serve --data "$RUN_DIR/desk-data" --config "$RUN_DIR/desk-config.json" \
  --port "$DESK_PORT" --test-clock > "$RUN_DIR/desk.log" 2>&1 &
PIDS="$PIDS $!"
for _ in $(seq 1 40); do curl -s -o /dev/null "http://127.0.0.1:$DESK_PORT/" && curl -s -o /dev/null "http://127.0.0.1:$RESEND_PORT/" \
  && curl -s -o /dev/null "http://127.0.0.1:$SITE_PORT/robots.txt" && break; sleep 0.25; done
curl -s -o /dev/null "http://127.0.0.1:$DESK_PORT/" || fail "fleet desk did not start: $(cat "$RUN_DIR/desk.log")"

step "Product fleets: provision, schedules, prospect, draft, approve, send, caps, unsubscribe, follow-up, customers, support, reports, digest"
python3 -I "$HERE/e2e.py" --volary "$BASE" --token-file "$TOKEN_FILE" --run-dir "$RUN_DIR" --secrets "$S" \
  --rig-port "$RIG_PORT" --rig-addr "$RIG_ADDR" --ca "$RUN_DIR/rig/ca.pem" --desk-host "$DESK" \
  --dir-host "$DIR" --desk-url "http://127.0.0.1:$DESK_PORT" --fake-resend-log "$RUN_DIR/fake-resend.jsonl" 2>&1 | tee "$RUN_DIR/e2e.log"
RC=${PIPESTATUS[0]}

step "Signed run record, verified independently"
AGENTS=""
for p in optoutly aeorank; do for r in prospector outreach followup marketing onboarding support reports sender; do AGENTS="$AGENTS${AGENTS:+,}$p-$r"; done; done
save_record "$RUN_DIR" "$AGENTS"
api GET '/v1/system/egress/log?limit=2000' > "$RUN_DIR/egress.json"
V=false; [ "${RECORD_RC:-1}" = 0 ] && V=true
for p in optoutly aeorank; do
  printf '{"verified":%s,"image":"%s","agents":["%s-*"]}' "$V" "${IMAGE_SHA:0:16}" "$p" |
    curl -s -o /dev/null -K <(printf 'header = "Authorization: Bearer %s"\n' "$(cat "$S/admin")") -H 'Content-Type: application/json' \
      --data-binary @- "http://127.0.0.1:$DESK_PORT/admin/$p/records"
done
rm -rf "$S"
say "evidence: $RUN_DIR (results.json, e2e.log, desk-data/, fake-resend.jsonl, rig.log, egress.json, run-record.json, verify.txt)"
if [ -z "${VOLENT_URL:-}" ] && [ "$KEEP" != 1 ]; then "$EX_LIB/proof-volary.sh" down >/dev/null; fi
[ "$RC" = 0 ] && [ "${RECORD_RC:-1}" = 0 ] && say "PASS" || { say "FAIL (e2e rc=$RC, record rc=${RECORD_RC:-?})"; exit 1; }
