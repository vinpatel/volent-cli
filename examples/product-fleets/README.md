# Product fleets on VOLENT: Optoutly and AEOrank

The daily business of two products, run by agents on one volary: finding prospects, outreach,
marketing drafts, onboarding, support, weekly reports, renewal reminders, and one scoreboard
across both products. Agents do the work. Vin approves every email before it goes out, and every
post before he publishes it. Every run leaves a signed record.

This is the fleet for the 7-day revenue proof (2026-12-27 to 2027-01-03): if Optoutly and AEOrank
earn real revenue with their business run this way, the platform is proven. The products' own
delivery (removals, scans, fix pull requests) runs on their own agents, described in
`design/company-fleet/{optoutly,aeorank}-on-volent.md`. This directory is the business around them.

## The agents (the same eight roles for each product)

| Agent (`<product>-…`) | Model config | Schedule (UTC) | Does | Sends anything? |
|---|---|---|---|---|
| `prospector` | `fleet-fast` | daily 06:05 | Finds up to 10 **businesses** a day on one public directory whose terms allow it: name, business contact as written on the page, source URL | no |
| `outreach` | `fleet-writer` | daily 06:35 | Reads each new prospect's public profile and drafts a short first email | no: the draft waits for Vin |
| `followup` | `fleet-writer` | daily 06:50 | One follow-up, 4 days after a first email with no reply | no: the draft waits for Vin |
| `marketing` | `fleet-writer` | daily 07:15 | The day's post for one channel, from a topic list and the product's measured facts | never: Vin posts approved drafts himself |
| `onboarding` | `fleet-fast` | every 2 hours | Welcome, first-results and check-in emails for new paying customers | no: each email waits for Vin |
| `support` | `fleet-writer` | every 30 minutes | Drafts a reply from the help facts, or escalates the ticket to Vin | no: each reply waits for Vin |
| `reports` | `fleet-fast` | daily 08:30 | Weekly customer report from the customer's own figures; renewal reminder before an annual plan renews | no: each email waits for Vin |
| `sender` | `fleet-fast` | every 15 minutes | Has the desk send each email Vin approved, one at a time | only what Vin approved |

AEOrank's schedules run 2 minutes after Optoutly's. The volary's daily digest goes to the desk at
07:45 UTC, and the desk emails Vin one scoreboard for both products.

Agents are rendered from one set of manifests (`agents/*.agent.yaml`, with `{{P}}` for the
product); everything that differs between products is in `products/<product>.json`: the story, the
measured facts the agents may cite, banned phrases, sending addresses, caps, prospect segments,
marketing topics, onboarding steps, support help facts and sensitive words, report labels and
renewal rules.

## How it fits together

```
 public directory ──read──▶ prospector, outreach ─┐
 (allowed hosts only)                              │   http tools, one bearer token per product,
 onboarding, support, reports, marketing, ────────┼──▶ fleet desk (files on /data, no database)
 followup, sender                                  │     prospects, customers, tickets, THE OUTBOX
                                                   │
 Vin ──approves each email (review link in the scoreboard, or the admin API)──▶ outbox
 outbox ──only approved emails, exactly as approved──▶ Resend (key held by the desk only)
 Stripe webhooks (signed) ──▶ desk: paying customers, revenue, renewal dates
 the product's app (signed) ──▶ desk: each customer's weekly figures
 Resend webhooks (signed) ──▶ desk: replies, unsubscribes, bounces, support tickets
 volary digest (daily) ──▶ desk ──▶ one scoreboard email to Vin
```

**The outbox, and why approvals are no longer tied to a run.** A volary approval holds a tool call
inside a run, and a run ends after at most one hour, so an approval had to come within the hour.
Here every draft waits in the desk until Vin approves that exact email, for as long as it takes.
The approval is bound to the sha256 of the email as it will be sent. At send time the desk
recomputes it and refuses an email that changed, one to a suppressed address, a follow-up to
someone who replied, an email to a canceled customer, and anything over the day's cap; capped
emails wait for the next day. The sender agent runs every 15 minutes and sends whatever Vin
approved since. Each send's Resend id is the receipt: it goes back into the sender's journal on the
volary (and so into the signed record) and into the desk's records.

**What the desk enforces** (rules a model must not be trusted with):

- **Sources.** Only `https` pages on the product's `source_hosts`. A contact email is kept only if
  it is written on its source page; the desk reads the page again. Nothing is guessed or built.
  Businesses only (each product lists its allowed segments); countries whose consent rules are not
  checked yet (Germany, Austria) are refused.
- **Lint.** Banned phrases (shared and per product, including "fully autonomous" and competitor
  names), and no number that is not a measured, dated fact. In a customer email the customer's own
  figures (from the usage feed or the billing system) are allowed too, and nothing else.
- **A prospect's AEOrank score is measured, never estimated.** Before the outreach agent gets an
  AEOrank prospect, the desk runs `aeorank-cli scan` (0.1.2 or newer; `prospect_scanner` in
  `desk.json`) on the prospect's site. An older CLI is refused (0.1.1 always scores Sitemap
  Presence 0, aeorank #33): the scan is recorded as failed, `cli_version_has_known_scoring_bug`. It keeps the score and up to 3 failing checks as that
  prospect's facts, each with the scan time and the CLI version. A draft may quote only those: any
  other number is refused, a score claim must equal the recorded score, and if no scan succeeded
  (not installed, site unreadable, home page not 200, no score) there is no score line at all, in
  numbers or in words. The CLI runs with `desk/aeorank_gate.mjs`, which hands every `fetch()` to
  the desk's egress gate and refuses any other connection. The gate allows only `GET`, `https` on
  port 443, the website host written on the prospect's public source page (and its www/apex
  twin), and hosts that resolve to public addresses only, and it re-checks every redirect hop. It
  resolves each host once, validates the answer and connects to exactly that address (Host header,
  SNI and certificate name stay the host), so a resolver cannot rebind it to a private address. It
  sends no cookies or credentials. Each scan has a request budget and a time limit.
- **CAN-SPAM.** The desk writes the footer: the postal address, why the person gets the email, and
  a signed unsubscribe link, plus `List-Unsubscribe` and `List-Unsubscribe-Post` (RFC 8058
  one-click). While the postal address is still `POSTAL_ADDRESS_TODO` the desk refuses every
  email draft (posts are not emails and are still drafted).
- **Caps.** Outreach (first emails and follow-ups) and customer email have separate daily caps
  (`caps` in the product file; outreach starts at 5 a day to warm the sending domain).
- **Customer privacy.** Agents see a customer reference, the plan and, for AEOrank only, a first
  name. They never see a customer's email address; the desk adds it when it sends. Optoutly shares
  no first name, in line with its rule that no customer personal data reaches a volary.
- **Support.** Contact details are removed from ticket text before an agent sees it. Tickets that
  touch money, refunds, cancelling, legal matters, privacy or data requests, account security or
  personal safety are escalated by the desk on arrival, never shown to a model, and Vin gets a
  short alert. The support agent escalates anything else it is unsure about. A reply to an
  escalated ticket, or a reply that itself touches those subjects, is refused.
- **Signed inputs.** Resend webhooks (Svix), Stripe webhooks (`Stripe-Signature`) and the product's
  usage feed (Standard Webhooks) must carry a valid, fresh signature; replays are ignored.
- **Test-mode money is not revenue.** Stripe events with `livemode: false` are counted only when
  the desk runs with `count_test_mode` (the e2e test does; production does not).

## The scoreboard

Daily, after the volary's digest arrives, the desk emails Vin (and serves at
`GET /admin/scoreboard`):

- per product and in total: paying customers, revenue, agent runs (succeeded + failed: this image's
  digest over-counts "started"), receipts (emails sent with a provider receipt, each after its
  approval), approvals given, model spend from the volary's ledger, fixed cost, **cost per paying
  customer**;
- the outreach funnel: prospects, sent, follow-ups, replies, meetings asked, unsubscribes;
- what needs Vin: emails waiting for approval (with a review link each), support tickets
  escalated, approved posts ready to paste.

## Endpoints

| Who | Path | Auth |
|---|---|---|
| Agents of product `P` | `POST /P/api/{prospects, write/next, draft, followup/next, marketing/next, post, onboarding/next, support/next, support/escalate, support/reply, report/next, send/next, send/dispatch}` | `FLEET_P_AGENT_TOKEN` |
| The volary's digest | `POST /api/digest` | `FLEET_DESK_DIGEST_TOKEN` |
| Resend, Stripe, the product's app | `POST /P/hooks/{resend, stripe, usage}` | signature, per product |
| Vin | `GET /admin/scoreboard`, `GET /admin/P/items?status=pending`, `POST /admin/P/items/<id>/decide {decision, sha256}`, `POST /admin/P/items/<id>/posted`, `POST /admin/P/tickets/<id>/close`, `GET /admin/P/export.csv` | `FLEET_DESK_ADMIN_TOKEN` |
| Vin, from the scoreboard email | `GET/POST /r/P/<item>.<expiry>.<mac>` (shows one email; Approve and Reject are a POST, so link scanners cannot approve) | signed link, 14 days |
| Recipients | `GET/POST /u/P/<token>` | signed link |

## What is limited

- Approved posts are not published by anyone but Vin. There is no social-network integration.
- The usage feed (each customer's weekly figures) needs a small signed POST from each product's
  app (`/P/hooks/usage`). Until a product sends it, its weekly report is not drafted; onboarding
  and renewal reminders work from Stripe alone.
- Resend inbound: the desk expects `from`, `to`, `subject` and `text` in `email.received`. If
  Resend sends only metadata, the desk must fetch the body from Resend's API. Check at go-live.
- Tool arguments are not checked against each tool's JSON schema by the volary; the desk checks
  every argument that matters, and sends only what Vin approved.
- `prospecting.source_hosts` is empty in both product files on purpose: Vin picks a directory and
  checks its terms first. Until then the go-live script does not create the prospectors.

## Tests (nothing real)

```sh
python3 -I tests/test_desk.py                       # the desk's rules, no volary (11 tests)
VOLENT_PROOF_IMAGE=/path/to/volent.raw ./e2e.sh      # both fleets on a proof volary
```

`e2e.sh` boots a private proof volary and runs the fixture directory (`fixture-site/`, six made-up
businesses on `.example` domains), a fake Resend and the desk with a test clock. `e2e.py` provisions
both fleets with `fleet.py` (the code the go-live script uses) and plays days 1, 2, 3, 5 and 8 with
synthetic prospects, synthetic Stripe events and synthetic tickets. The model is the scripted test
model (`script.json` from `gen_script.py`): no key, no cost, token counts are bytes/4 estimates. The
signed record is verified with `tools/verify-record`. Results: `runs/<time>/results.json`.

## Going live

See `RUNBOOK.md` (daily operation and compliance), `DEPLOY-DESK.md` (the desk on Control's Fly
machine) and the go-live script kept with VOLENT's launch files, which asks for keys in hidden
prompts.
