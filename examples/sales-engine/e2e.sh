#!/usr/bin/env bash
# VOLENT sales engine, end to end, with nothing real: five agents on one proof volary find three
# SYNTHETIC prospects on a local fixture directory, research them and draft first emails. Every
# draft waits in the sales desk's outbox until a stand-in person approves that exact email (on the
# same day or days later); the sender then has the desk send it through a FAKE Resend. The cap
# holds, an unsubscribe is honoured, one follow-up goes after four (simulated) days, and the daily
# digest reaches Vin's inbox on the fake Resend. The signed run record is verified at the end.
#
#   VOLENT_PROOF_IMAGE=/path/to/company-fleet.raw ./e2e.sh [--keep]
#
# Needs: a Company Fleet image, python3, curl, Go (or prebuilt tools/bin).
#
# What is real and what is not:
#   - The volary, its egress gate, vault, approvals, budgets, ledger, digest and signed record are real.
#   - The model is the scripted test model (no key, no cost; token counts are bytes/4 estimates).
#   - Resend is fake_resend.py on this machine. The Resend key (held by the desk only) is a random string.
#     No email leaves this machine; the .example addresses cannot receive mail anyway.
#   - The prospects are made up: fixture-site/ is a synthetic partner directory.
#   - The sales desk (desk/sales_desk.py) is the real program, on this machine, with a test clock.
#
# The volary reaches the services through tools/proofrig, a TLS + HTTP/2 front at names it resolves
# to the QEMU host alias 192.88.99.2: sales-desk.proof.test, api.resend.proof.test,
# directory.proof.test, and llm.proof.test (the scripted model). Every call goes through the gate.
set -u
set -o pipefail
: "${VOLENT_RIG_PORT:=18475}"; export VOLENT_RIG_PORT     # fixture-site canonical URLs use 18475
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/../lib/common.sh"
parse_common_args "$@"
[ "$MODEL_MODE" = mock ] || fail "this example runs with the scripted model only (no real email path in the test)"
need curl; need python3
build_tools

DESK_PORT="${SALES_DESK_PORT:-4091}"; RESEND_PORT="${FAKE_RESEND_PORT:-4092}"; SITE_PORT="${FIXTURE_SITE_PORT:-4093}"
DESK=sales-desk.proof.test; RESEND=api.resend.proof.test; DIR=directory.proof.test

if [ -z "${VOLENT_URL:-}" ]; then
  [ -r "${VOLENT_PROOF_IMAGE:-}" ] || fail "set VOLENT_PROOF_IMAGE to the Company Fleet image (.raw)"
  "$EX_LIB/proof-volary.sh" status >/dev/null 2>&1 || "$EX_LIB/proof-volary.sh" up || fail "could not boot the proof volary"
  NODE="$("$EX_LIB/proof-volary.sh" node-dir)"; BASE="http://127.0.0.1:$(cat "$NODE/port")"; TOKEN_FILE="$NODE/api-token"
  TARGET="proof volary (Company Fleet image)"; IMAGE_SHA="$(cat "$NODE/image-sha256" 2>/dev/null)"
else resolve_target; fi
RUN_DIR="$HERE/runs/$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN_DIR"
PIDS=""
cleanup_sales() { for p in $PIDS; do kill "$p" 2>/dev/null; done; cleanup_common; }
trap cleanup_sales EXIT
step "Volary"; check_health

step "Throwaway secrets (nothing real)"
S="$RUN_DIR/secrets"; mkdir -p "$S"; chmod 700 "$S"
for t in agent digest admin unsub resend digest_resend; do head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$S/$t"; chmod 600 "$S/$t"; done
printf 'whsec_%s' "$(head -c 24 /dev/urandom | base64 | tr -d '\n')" > "$S/webhook"; chmod 600 "$S/webhook"

step "Fixture directory, fake Resend, sales desk (test clock on, daily cap 2 so the cap shows with 3 prospects)"
python3 -I -m http.server "$SITE_PORT" --bind 127.0.0.1 --directory "$HERE/fixture-site" > "$RUN_DIR/fixture-site.log" 2>&1 &
PIDS="$PIDS $!"
python3 -I "$HERE/fake_resend.py" --port "$RESEND_PORT" --key-files "$S/resend,$S/digest_resend" --log "$RUN_DIR/fake-resend.jsonl" > "$RUN_DIR/fake-resend.err" 2>&1 &
PIDS="$PIDS $!"
python3 -I - "$HERE/config.example.json" "$RUN_DIR/desk-config.json" "$VOLENT_RIG_PORT" "$SITE_PORT" "$DESK_PORT" "$RUN_DIR/rig/ca.pem" <<'PY'
import json, sys
src, dst, rig, site, desk, ca = sys.argv[1:]
c = json.load(open(src))
c.update(source_hosts=["directory.proof.test"], daily_send_cap=2,
         source_rewrite={"https://directory.proof.test:%s" % rig: "http://127.0.0.1:%s" % site},
         public_url="http://127.0.0.1:%s" % desk, digest_to="vin@digest.example",
         resend_base="http://127.0.0.1:4092")   # the desk runs on this machine: it reaches the fake Resend directly
c["sender"].update(**{"from": "Vin Patel <vin@outreach.example>", "reply_to": "vin@outreach.example",
                      "postal_address": "VOLENT (test), 1 Example Street, Testville, TS 00000"})
c["unsubscribe_mailto"] = "unsubscribe@outreach.example"
json.dump(c, open(dst, "w"), indent=1)
PY
step "Rig: TLS + HTTP/2 front for the desk, the fake Resend and the fixture directory, and the scripted model"
RIG_NAMES="llm.proof.test,$DESK,$RESEND,$DIR"
"$EX_BIN/proofrig" -listen "127.0.0.1:$RIG_PORT" -certdir "$RUN_DIR/rig" -names "$RIG_NAMES" \
  -proxy "$DESK=http://127.0.0.1:$DESK_PORT,$RESEND=http://127.0.0.1:$RESEND_PORT,$DIR=http://127.0.0.1:$SITE_PORT" \
  -scripts "$HERE/script.json" -log "$RUN_DIR/rig.log" > "$RUN_DIR/rig.err" 2>&1 &
RIG_PID=$!
for _ in $(seq 1 40); do [ -s "$RUN_DIR/rig/ca.pem" ] && break; sleep 0.25; done
kill -0 "$RIG_PID" 2>/dev/null || fail "proofrig did not start: $(cat "$RUN_DIR/rig.err")"
SALES_DESK_AGENT_TOKEN="$(cat "$S/agent")" SALES_DESK_DIGEST_TOKEN="$(cat "$S/digest")" SALES_DESK_ADMIN_TOKEN="$(cat "$S/admin")" \
SALES_DESK_UNSUB_SECRET="$(cat "$S/unsub")" RESEND_WEBHOOK_SECRET="$(cat "$S/webhook")" RESEND_API_KEY="$(cat "$S/resend")" \
  python3 -I "$HERE/desk/sales_desk.py" serve --data "$RUN_DIR/desk-data" --config "$RUN_DIR/desk-config.json" \
  --port "$DESK_PORT" --test-clock > "$RUN_DIR/desk.log" 2>&1 &
PIDS="$PIDS $!"
for _ in $(seq 1 40); do curl -s -o /dev/null "http://127.0.0.1:$DESK_PORT/" && curl -s -o /dev/null "http://127.0.0.1:$RESEND_PORT/" \
  && curl -s -o /dev/null "http://127.0.0.1:$SITE_PORT/robots.txt" && break; sleep 0.25; done
curl -s -o /dev/null "http://127.0.0.1:$DESK_PORT/" || fail "sales desk did not start: $(cat "$RUN_DIR/desk.log")"

step "Sales engine: provision, schedule, prospect, research, write, outbox approvals, sends, cap, unsubscribe, follow-up, digest"
python3 -I "$HERE/e2e.py" --volary "$BASE" --token-file "$TOKEN_FILE" --run-dir "$RUN_DIR" --secrets "$S" \
  --rig-port "$RIG_PORT" --rig-addr "$RIG_ADDR" --ca "$RUN_DIR/rig/ca.pem" --desk-host "$DESK" --resend-host "$RESEND" \
  --dir-host "$DIR" --desk-url "http://127.0.0.1:$DESK_PORT" --fake-resend-log "$RUN_DIR/fake-resend.jsonl" 2>&1 | tee "$RUN_DIR/e2e.log"
RC=${PIPESTATUS[0]}

step "Signed run record, verified independently"
save_record "$RUN_DIR" "sales-prospector,sales-researcher,sales-writer,sales-sender,sales-followup"
api GET '/v1/system/egress/log?limit=1000' > "$RUN_DIR/egress.json"
rm -rf "$S"
say "evidence: $RUN_DIR (results.json, e2e.log, crm.csv, desk-data/, fake-resend.jsonl, rig.log, egress.json, run-record.json, verify.txt)"
if [ -z "${VOLENT_URL:-}" ] && [ "$KEEP" != 1 ]; then "$EX_LIB/proof-volary.sh" down >/dev/null; fi
[ "$RC" = 0 ] && [ "${RECORD_RC:-1}" = 0 ] && say "PASS" || { say "FAIL (e2e rc=$RC, record rc=${RECORD_RC:-?})"; exit 1; }
