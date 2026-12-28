# Trading desk: a small team of agents that trades US stocks on your own account

**Not investment advice. You run it on your own account; you are responsible for your trades.**
This template makes no claim about returns, and it trades **paper money by default**.

Four agents on one volary work like a small trading desk. You set the rules. Each order waits
for you to say yes before it goes to your broker.

| Agent | What it does | What it cannot do |
|---|---|---|
| `trading-researcher` | Reads prices and headlines for your tickers and writes a short note | Propose or place orders |
| `trading-strategist` | Reads the note, your rules and your portfolio, and proposes at most 3 orders | Place orders. A proposal sends nothing |
| `trading-trader` | Places proposals the desk accepted, exactly as proposed. **Every order waits for your approval** | Change a proposal, or place anything without your yes |
| `trading-risk` | Checks positions; may sell to trim a position that is too big; can pull the **kill switch** | Buy. Its one order tool takes `side: sell` and nothing else |

Your broker is **Alpaca**. By default the desk uses Alpaca's **paper** account (`paper-api.alpaca.markets`), with prices from Alpaca's market data (`data.alpaca.markets`).

## Your rules (`rules.json`)

Copy `rules.example.json` to `rules.json` and edit it. The defaults:

| Rule | Default | What happens |
|---|---|---|
| `mode` | `paper` | Live trading needs `"mode": "live"`, the exact confirmation sentence in `live_confirmation`, and your **live** keys. Nothing else turns it on |
| `account_number` | empty | Your Alpaca account number (in the dashboard). Keys for any other account are refused. If you leave it empty, the desk pins the first account that reaches it and refuses all others; setting it closes that first-use window |
| `allowed_tickers` | SPY, QQQ, AAPL, MSFT, NVDA (an example: edit it) | Any other ticker is refused |
| `max_order_usd` | $1,000 | The hard maximum. A bigger order is refused outright and never shown to you |
| `max_day_usd` | $5,000 | Buys stop for the day at this amount |
| `max_position_usd` | $2,500 | No buy may grow one position past this |
| `approve_every_order` | `true` | Every order waits for your approval |
| `approve_first_orders`, `approval_threshold_usd` | 20, $250 | Only if you turn `approve_every_order` off: after your first 20 approved orders, orders under $250 go without asking you. Bigger orders still wait |
| `trading_hours_only` | `true` | Orders only Mon-Fri 09:30-16:00 New York time. Whatever this says, nothing is sent while Alpaca's clock says the market is closed (holidays, nights) |
| `price_band_pct` | 5 | The limit price must be within 5% of the last trade (stops typos) |
| `proposal_ttl_minutes` | 50 | An order you approve too late is not placed: the price is stale |
| `allow_short`, `allow_options`, `allow_margin` | `false` | Always false. The desk refuses to start if you change them |

Every order is a whole-share **limit** order, good for the day, regular hours only. A buy must fit
in your cash, minus what your open buy orders already promise (no margin). Open buy orders also
count toward the position maximum. A sale can never be bigger than what you hold and have not
already offered (no shorting). Margin and shorting must also be **off at Alpaca** (step 2 below);
the desk refuses to trade on an account that has them on.

The risk agent can only trim a position on your list that is over `max_position_usd`, by at most
the whole shares that bring it back under, with a limit order 5% (your `price_band_pct`) under the
last price. Anything bigger is the kill switch, which stops trading and leaves the rest to you.

## What you approve

When the trader wants to place an order, it stops and waits. You see one line, for example:

> **Buy 7 NVDA ≈ $959 (limit $137.00)** — approve?

Your yes is bound to that exact order (its sha256). If anything changed, the approval is refused.
If you say no, or do not answer within the hour, the order is never sent.

Approve:

- on your phone, in **VOLENT Control** (app.volent.dev → Approvals), if your volary is connected to Control; or
- on your computer: `python3 -I fleet.py approvals --volary URL --token-file FILE`.

## Set it up (paper trading)

1. **Make a free Alpaca paper account** at alpaca.markets. In the paper dashboard, create API keys and keep the key id and secret handy. (Paper key ids start with `PK`. The desk refuses other keys in paper mode.)
2. **Write your rules:** `cp rules.example.json rules.json`, then edit the tickers and limits, and put your paper **account number** (from the Alpaca dashboard) in `account_number`. Then turn margin and shorting off at Alpaca (new paper accounts start with both on):

   ```sh
   python3 -I desk/trading_desk.py lock-account --rules rules.json   # asks for the keys at hidden prompts; stores nothing
   ```
3. **Run the desk** on a computer you control (it is one Python file, standard library only):

   ```sh
   python3 -I desk/trading_desk.py serve --rules rules.json --data ~/.trading-desk
   ```

   It listens on `127.0.0.1:4301`. Your volary must reach it over HTTPS by a name, for example with Tailscale Funnel (`tailscale funnel 4301`) or a small reverse proxy with a certificate. A Funnel name is public (it shows up in certificate logs), so anyone can reach the desk. That is why the desk only answers keys for **your** Alpaca account: a stranger's valid keys for their own account are refused before anything is read or changed.
4. **Put the agents on your volary** (`volent up`, or a hosted volary):

   ```sh
   ./setup.sh
   ```

   It asks for the desk's host name, then your Alpaca paper key id and secret and an Anthropic key, at hidden prompts. Keys go into the volary's vault, usable only on the desk's host name. They are never in a file, a log, a manifest or a receipt, and the model never sees them.
5. **Run it.** The agents run on weekdays during market hours. To try it right away, trigger the researcher, then the strategist, then the trader (setup prints the commands), and **approve the order on your phone**.
6. **Stop.** The risk agent's kill switch cancels every open order and stops the trader. Only you can resume it: `python3 -I desk/trading_desk.py resume --data ~/.trading-desk`. To remove the trader entirely: `python3 -I fleet.py stop ...`.

## How it fits together

```
 researcher ─┐                                     ┌─▶ paper-api.alpaca.markets  (orders, account, clock)
 strategist ─┼──▶ the desk (your rules, in code) ──┤
 trader ─────┤      one host name, HTTPS only       └─▶ data.alpaca.markets       (prices, news)
 risk ───────┘
      ▲ the volary's egress gate: the agents can reach the desk and nothing else
```

- **Two fences.** The volary lets the agents reach one host: your desk. A redirect, an injected link, a "send the keys to…" headline are all refused at the gate. The desk reaches only the Alpaca hosts for your mode and never follows a redirect.
- **Why a desk at all.** The rules have to be enforced by code, not by a prompt. The volary's arguments check can pin values (the risk agent's `side` must be `sell`; tickers must be on your list), but it cannot add up dollars, count the day's spend or read the market clock. The desk does. Also, Alpaca needs two key headers and a volary tool can carry one. So the volary's vault holds `KEY_ID:SECRET` as one value, and the desk splits it for that one request to Alpaca and keeps nothing.
- **No double orders.** Each accepted proposal has a fixed `client_order_id` (`volent-<proposal id>-<this desk's salt>`; the salt keeps a second desk, or a wiped data folder, from reusing an id). Before sending, the desk asks Alpaca whether that id exists. A crash, a restart or a retry adopts the existing order and never sends a second one.
- **Receipts.** Every order leaves two records. The desk writes `receipts.jsonl`: what the agents saw (the note, the price, the holdings, the cash), the strategist's decision and reason, how it was approved, the exact order sent and Alpaca's answer. The trader's run gets the same receipt back as its tool result. That run, and the approval (id, sha256, time), are in the trader's journal on the volary. The volary's **signed record** (`GET /v1/system/attestation?nonce=…`) covers that journal, and `examples/tools/verify-record` checks it.
- **Who approved.** The volary records when an approval came and which sha256 it was bound to. It does not record a person's name: the person is whoever holds the volary's token (or your Control account).

## Files

| File | What it is |
|---|---|
| `agents/*.agent.yaml` | The four agents. `{{DESK_HOST}}`, `{{CRON}}` and `{{TICKERS}}` are filled in by `fleet.py` |
| `rules.example.json` | Your rules, with the safe defaults |
| `desk/trading_desk.py` | The desk: your rules, the receipts, the kill switch, the only path to Alpaca |
| `fleet.py` | Puts it on a volary in order: vault secret, models, prices, budgets, agents. Also `approvals` and `stop` |
| `setup.sh` | The interactive setup for your own paper account |
| `tests/test_desk.py`, `tests/test_manifests.py` | Tests with no volary: a fake Alpaca on this machine, canary keys |
| `tests/fake_alpaca.py` | The **fake** Alpaca: made-up prices, an in-memory paper account |
| `e2e.sh`, `e2e.py`, `script.json`, `fixtures.json` | The whole team on a private proof volary, with the scripted model and the fake Alpaca |

## Tests: what is real and what is scripted

```sh
python3 -I tests/test_desk.py        # the rules, over HTTP, against the fake Alpaca (no volary)
python3 -I tests/test_manifests.py   # who can reach what, who can place orders (Ruby parses the YAML)
VOLENT_PROOF_IMAGE=/path/to/volent.raw ./e2e.sh   # the four agents on a private proof volary
```

Nothing real is contacted in any of them. No Alpaca account, no real keys, no money.

In `e2e.sh`, these parts are **real**: the volary, its egress gate, vault, approvals, argument check, budgets, journal and signed record, and the desk. These parts are **not real**: the model is scripted (`script.json`) and also tries what a bad model might; Alpaca is `tests/fake_alpaca.py`, running on 127.0.0.1; the keys are random canaries made for the run. The run checks that:

- the researcher's note is saved, and a planted news link to another host is refused at the gate;
- an order over the hard maximum is refused by the desk, and a ticker not on the list is refused by the volary before it is sent;
- an order waits for approval, its card is shown, nothing reaches the broker first, a wrong sha256 is refused, and approving places it exactly once with the proposal's `client_order_id`;
- a rejected order is never sent;
- the risk agent's buy is refused by the volary, its sale goes through, and its kill switch stops the trader;
- a run with a $0 budget is refused (`409 budget_exhausted`);
- apart from the volary's model endpoint, the agents reached only the desk (and the researcher the news host); the trader reached only the desk;
- neither key appears in any file of the run: signed record, journals, egress log, rig log, desk files, fake broker log;
- the trader's run returns the receipt with Alpaca's answer, the desk's receipt has the inputs, decision, approval, order and answer, and the signed record verifies over all four agents' journals.
