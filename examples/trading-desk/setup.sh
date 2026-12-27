#!/usr/bin/env bash
# Trading desk: put the four agents on your volary, with YOUR Alpaca PAPER keys.
#
#   ./setup.sh
#
# Before you run it:
#   1. a free Alpaca paper account (alpaca.markets): copy the paper API key id and secret;
#   2. the desk running on a computer you control, reachable over HTTPS by a name
#      (see README: "Run the desk");
#   3. rules.json (copy rules.example.json and edit; paper and approve-every-order by default).
#
# Keys are typed at hidden prompts and passed through a pipe (never the command line, never a
# file). They go into the volary's vault, usable only on the desk's host name.
# Not investment advice. You run it on your own account; you are responsible for your trades.
set -u
set -o pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
die() { printf 'setup: %s\n' "$*" >&2; exit 1; }
command -v python3 >/dev/null || die "python3 is required"
RULES="${TRADING_RULES:-$HERE/rules.json}"
[ -r "$RULES" ] || die "no $RULES: copy rules.example.json to rules.json and edit it"
python3 -I -c 'import sys; sys.path.insert(0, sys.argv[2]); import trading_desk as t; r = t.load_rules(sys.argv[1]); print("rules: %s mode, tickers %s, max $%s per order, $%s per day, approve every order: %s" % (r["mode"], ",".join(r["allowed_tickers"]), r["max_order_usd"], r["max_day_usd"], r["approve_every_order"]))' "$RULES" "$HERE/desk" || die "rules.json is not valid"

NODE="${VOLENT_NODE_DIR:-$HOME/Library/Application Support/Volent/node}"
[ "$(uname -s)" = Darwin ] || NODE="${VOLENT_NODE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/volent/node}"
VOLARY="${VOLENT_URL:-}"; TOKEN_FILE="${VOLENT_TOKEN_FILE:-}"
if [ -z "$VOLARY" ]; then
  [ -r "$NODE/port" ] || die "no running volary (start one with 'volent up', or set VOLENT_URL and VOLENT_TOKEN_FILE)"
  VOLARY="http://127.0.0.1:$(cat "$NODE/port")"; TOKEN_FILE="$NODE/api-token"
fi
[ -r "$TOKEN_FILE" ] || die "cannot read the volary token ($TOKEN_FILE)"

printf "The desk's HTTPS host name (e.g. desk.your-tailnet.ts.net): "; read -r DESK_HOST
case "$DESK_HOST" in ""|*/*|*" "*|http*) die "just the host name, e.g. desk.example.com" ;; esac
printf 'Alpaca PAPER key id (input hidden): '; IFS= read -rs KID; printf '\n'
printf 'Alpaca PAPER secret key (input hidden): '; IFS= read -rs KSEC; printf '\n'
printf 'Anthropic API key for the agents (input hidden): '; IFS= read -rs MK; printf '\n'
case "$KID$KSEC$MK" in *[!A-Za-z0-9/+=_-]*) unset KID KSEC MK; die "a key has characters keys do not have" ;; esac

{
  printf '{"volary":"%s","token":"%s","desk_host":"%s","alpaca_keys":"%s:%s",' "$VOLARY" "$(tr -d '\n' < "$TOKEN_FILE")" "$DESK_HOST" "$KID" "$KSEC"
  printf '"models":{"trading-fast":{"provider":"anthropic","api_key":"%s","model":"claude-haiku-5-5"},"trading-careful":{"provider":"anthropic","api_key":"%s","model":"claude-sonnet-5-5"}},' "$MK" "$MK"
  printf '"prices":[{"provider":"anthropic","model":"claude-haiku-5-5","input_usd_per_mtok":0.10,"output_usd_per_mtok":0.50},{"provider":"anthropic","model":"claude-sonnet-5-5","input_usd_per_mtok":2.0,"output_usd_per_mtok":10.0}],'
  printf '"rules":'; cat "$RULES"; printf '}'
} | python3 -I "$HERE/fleet.py" provision
RC=$?
unset KID KSEC MK
[ "$RC" = 0 ] || die "provisioning failed"
cat <<EOF

Done. The agents run on weekdays during market hours (UTC schedules in fleet.py).
Try it now instead of waiting for the schedule:
  curl -s -X POST -H "Authorization: Bearer \$(cat '$TOKEN_FILE')" -H 'Content-Type: application/json' \\
       -d '{"input":"go"}' $VOLARY/v1/agents/trading-researcher/trigger      (then trading-strategist, then trading-trader)
Approve or reject each order:  python3 -I fleet.py approvals --volary $VOLARY --token-file '$TOKEN_FILE'
                     or on your phone: app.volent.dev -> Approvals (if this volary is connected to Control)
Stop everything:               python3 -I fleet.py stop --volary $VOLARY --token-file '$TOKEN_FILE'
EOF
