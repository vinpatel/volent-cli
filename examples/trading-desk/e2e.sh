#!/usr/bin/env bash
# Trading desk on VOLENT, end to end, with nothing real: four agents on a private proof volary,
# the real trading desk program on this machine, and a FAKE Alpaca (tests/fake_alpaca.py).
# No real broker, no real keys, no money, no network beyond this machine.
#
#   VOLENT_PROOF_IMAGE=/path/to/volent.raw ./e2e.sh [--keep]
#
# Needs: a VOLENT image with the Company Fleet features (vault, budgets, schedules), python3,
# curl, Go (or prebuilt tools/bin).
#
# What is real: the volary, its egress gate, vault, approvals, argument checks, budgets, journal
# and signed record; the trading desk and its rules. What is not: the model (scripted), Alpaca
# (a fake on 127.0.0.1 with made-up prices), the keys (random canaries made for this run).
set -u
set -o pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/../lib/common.sh"
parse_common_args "$@"
[ "$MODEL_MODE" = mock ] || fail "this example runs with the scripted model only"
need curl; need python3
build_tools
DESK_PORT="${TRADING_DESK_PORT:-4301}"; FAKE_PORT="${FAKE_ALPACA_PORT:-4302}"
DESK=trading-desk.proof.test; NEWS=news.proof.test

if [ -z "${VOLENT_URL:-}" ]; then
  [ -r "${VOLENT_PROOF_IMAGE:-}" ] || fail "set VOLENT_PROOF_IMAGE to a VOLENT image (.raw)"
  "$EX_LIB/proof-volary.sh" status >/dev/null 2>&1 || "$EX_LIB/proof-volary.sh" up || fail "could not boot the proof volary"
  NODE="$("$EX_LIB/proof-volary.sh" node-dir)"; BASE="http://127.0.0.1:$(cat "$NODE/port")"; TOKEN_FILE="$NODE/api-token"
  TARGET="proof volary"; IMAGE_SHA="$(cat "$NODE/image-sha256" 2>/dev/null)"
else resolve_target; fi
RUN_DIR="$HERE/runs/$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -p "$RUN_DIR"
PIDS=""
cleanup_desk() { for p in $PIDS; do kill "$p" 2>/dev/null; done; rm -rf "${S:-/nonexistent-dir}"; cleanup_common; }
trap cleanup_desk EXIT
step "Volary"; check_health

step "Canary keys for this run (random, not real Alpaca keys)"
S="$(mktemp -d -t trading-e2e-keys.XXXXXX)"; chmod 700 "$S"
printf 'PKE2E%s' "$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n' | tr a-f A-F)" > "$S/key_id"
head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$S/secret"; chmod 600 "$S"/*

step "FAKE Alpaca and the trading desk (test clock: Monday 10:00 New York)"
python3 -I "$HERE/tests/fake_alpaca.py" --port "$FAKE_PORT" --key-id "$(cat "$S/key_id")" --secret-file "$S/secret" \
  --log "$RUN_DIR/fake-alpaca.jsonl" > "$RUN_DIR/fake-alpaca.err" 2>&1 &
PIDS="$PIDS $!"
mkdir -p "$RUN_DIR/desk-data"; printf '2026-12-28T15:00:00Z' > "$RUN_DIR/desk-data/test-now"
python3 -I "$HERE/desk/trading_desk.py" serve --rules "$HERE/rules.example.json" --data "$RUN_DIR/desk-data" --port "$DESK_PORT" \
  --test-mode --test-upstream "trading=http://127.0.0.1:$FAKE_PORT,data=http://127.0.0.1:$FAKE_PORT" > "$RUN_DIR/desk.out" 2>&1 &
PIDS="$PIDS $!"
for _ in $(seq 1 40); do curl -s -o /dev/null "http://127.0.0.1:$DESK_PORT/api/health" && break; sleep 0.25; done
curl -s -o /dev/null "http://127.0.0.1:$DESK_PORT/api/health" || fail "desk did not start: $(cat "$RUN_DIR/desk.out")"

step "Rig: TLS + HTTP/2 front for the desk, the news fixture, and the scripted model"
RIG_NAMES="llm.proof.test,$DESK,$NEWS"
"$EX_BIN/proofrig" -listen "127.0.0.1:$RIG_PORT" -certdir "$RUN_DIR/rig" -names "$RIG_NAMES" \
  -proxy "$DESK=http://127.0.0.1:$DESK_PORT" -fixtures "$HERE/fixtures.json" \
  -scripts "$HERE/script.json" -log "$RUN_DIR/rig.log" > "$RUN_DIR/rig.err" 2>&1 &
RIG_PID=$!
for _ in $(seq 1 40); do [ -s "$RUN_DIR/rig/ca.pem" ] && break; sleep 0.25; done
kill -0 "$RIG_PID" 2>/dev/null || fail "proofrig did not start: $(cat "$RUN_DIR/rig.err")"

step "Trading desk: provision, research, propose, approve, reject, risk, kill switch, budget"
python3 -I "$HERE/e2e.py" --volary "$BASE" --token-file "$TOKEN_FILE" --run-dir "$RUN_DIR" --keys "$S" \
  --rig-port "$RIG_PORT" --rig-addr "$RIG_ADDR" --ca "$RUN_DIR/rig/ca.pem" --desk-host "$DESK" --news-host "$NEWS" \
  --fake-url "http://127.0.0.1:$FAKE_PORT" 2>&1 | tee "$RUN_DIR/e2e.log"
RC=${PIPESTATUS[0]}

step "Signed run record, verified independently"
save_record "$RUN_DIR" "trading-researcher,trading-strategist,trading-trader,trading-risk"
api GET '/v1/system/egress/log?limit=2000' > "$RUN_DIR/egress.json"
for a in researcher strategist trader risk; do api GET "/v1/agents/trading-$a/journal" > "$RUN_DIR/journal-$a.json"; done

step "The keys appear nowhere: record, journals, egress log, rig log, desk files, fake broker log"
LEAK=0
for f in "$S/key_id" "$S/secret"; do grep -rqF -- "$(cat "$f")" "$RUN_DIR" && LEAK=1; done
rm -rf "$S"
[ "$LEAK" = 0 ] && say "PASS  neither key appears in any file of this run ($RUN_DIR)" || { say "FAIL  a key appears in the run's files"; RC=1; }
say "evidence: $RUN_DIR"
if [ -z "${VOLENT_URL:-}" ] && [ "$KEEP" != 1 ]; then "$EX_LIB/proof-volary.sh" down >/dev/null; fi
[ "$RC" = 0 ] && [ "${RECORD_RC:-1}" = 0 ] && say "PASS" || { say "FAIL (e2e rc=$RC, record rc=${RECORD_RC:-?})"; exit 1; }
