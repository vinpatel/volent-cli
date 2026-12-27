# Sales engine on VOLENT

VOLENT's own daily outbound sales, run by five agents on one volary. Agents do the work;
a person approves every email before it goes out, whenever they get to it; every run leaves a
signed record.

| Agent | Model config | Schedule (production, UTC) | What it does | Held for approval |
|---|---|---|---|---|
| `sales-prospector` | `sales-fast` | daily 06:05 | Finds up to 10 new prospects on public directory pages: name, public business contact as written on the page, source URL | none |
| `sales-researcher` | `sales-fast` | daily 06:35 | One personal line per prospect, from the prospect's public profile | none |
| `sales-writer` | `sales-writer` | daily 07:05 | Drafts the first email in the approved story and plain words | none (drafting sends nothing) |
| `sales-followup` | `sales-writer` | daily 07:20 | Drafts one follow-up, 4 days after a first email with no reply | none (drafting sends nothing) |
| `sales-sender` | `sales-fast` | every 15 minutes | Has the desk send each email Vin approved, one at a time, up to the daily cap | the email itself, approved in the desk's outbox |

**Approvals live in the desk's outbox, not in an agent run.** Every draft (first email or
follow-up) waits there until Vin approves that exact email, by the signed review link in the daily
digest or the desk's admin API, the same day or a week later. A volary approval belongs to a run,
and a run ends after at most one hour, so before this change Vin had to approve within the hour
after 14:05 UTC. Now nothing waits on a run: the sender runs every 15 minutes and sends whatever was
approved since. The approval is bound to the sha256 of the email as it will be sent; the desk
recomputes it at send time and refuses an email that changed, one to a suppressed address, a
follow-up to someone who has replied, and anything over the daily cap. The Resend key is held by
the desk only; the volary never reaches Resend.

The daily digest is the volary's own digest (Company Fleet). It goes to the desk, which adds the
sales numbers (sent, replies, meetings asked, unsubscribes) to the volary's spend and pending
approvals and emails it to one address.

## How it fits together

```
 public directory ──read──▶ prospector ─┐
 (allowed hosts only)       researcher ─┤ http tools, bearer token from the vault
                            writer ─────┼──────────────▶ sales desk  (CRM files on /data, rules,
                            sender ─────┤                 signed unsubscribe links, Resend webhooks,
                            follow-up ──┘                 CSV export, digest relay, THE OUTBOX)
 Vin ──approves each email (review link / admin API)──▶ outbox ──sends after approval──▶ Resend API
 Resend webhooks (Svix-signed: replies, bounces, complaints) ──▶ sales desk
 volary digest (daily) ──▶ sales desk ──▶ one email to Vin
```

**Why a desk.** A volary runs no host code and has no file tool, and the durable journal is not
readable through the API in 1.0, so agents cannot keep shared state on the volary itself. The CRM
lives in the desk (`desk/sales_desk.py`, Python standard library, state in two files: `state.json`
and the append-only `events.jsonl`; no database), and the agents reach it through authenticated
`http` tools. This is the same pattern as AEOrank's backend. The desk also holds the rules a model
must not be trusted with:

- **Sources.** Only `https` pages on `source_hosts`. A contact email is kept only if it is written
  on the source page (the desk reads the page again). Nothing is guessed or built.
- **Draft lint.** Refuses banned phrases ("better than", "fully autonomous", competitor and partner
  names) and any number that is not in `measured_facts`, each with its date and source.
- **Footer.** The desk adds the sender's postal address, why the recipient is getting the email
  (the public listing) and a signed unsubscribe link, plus `List-Unsubscribe` and
  `List-Unsubscribe-Post` headers (RFC 8058 one-click). It refuses to draft while the postal
  address is not set.
- **Cap and suppression.** It sends an approved email only while today's sends are under
  `daily_send_cap` (20), and never one to a suppressed address; an approved email over the cap
  waits for the next day. Follow-ups count toward the cap.
- **Webhooks.** Resend signs its webhooks with Svix (Standard Webhooks, `svix-*` headers). The desk
  checks the signature, the timestamp window and replays. Replies stop the follow-up, a reply
  asking for a call counts as a meeting asked, and "unsubscribe" replies, bounces and complaints
  are added to the suppression list.

Resend webhooks go to the desk, not to the volary's `/v1/hooks/{name}`, because the volary checks
`webhook-*` header names and Resend sends `svix-*`, and because the state they change lives in the desk.

**The Work view lanes** in Control map without a new screen: Goals = prospects not yet sent
(`lanes.goals` in the desk's report), Waiting = the desk's outbox (`waiting_for_approval`),
Done = sent emails with their Resend id as the receipt (`lanes.done`), backed by the signed record.

**Budgets.** Model spend is capped by the volary's dollar budgets ($2 a day for the volary, $0.50 a
day per agent in the test). The send volume is capped by the desk (20 a day) and by each run's
`max_iterations`.

**Idempotency.** The desk sends each email to Resend with the draft id as the `Idempotency-Key`,
and a second dispatch of a sent draft returns the first receipt, so a run that resumes after a
crash does not send the same email twice.

## What is limited

- The researcher reads each prospect's **directory profile** (what the company published about
  itself), not the company's own website. Allowed hosts must be written in the manifest, and a
  host built from a `{placeholder}` grants nothing, so reading every prospect's own site would
  mean adding each host to the manifest. Not done in this version.
- Tool arguments are not checked against the tool's JSON schema by the volary. The guard on what
  is sent is the person who approves each email and the desk, which sends only what was approved.
- The production directory paths (`/partners/{page}/`, `/partner/{slug}/`) match the test
  fixture. Check them against the real directory, and its terms, before go-live.
- Resend inbound: the desk expects `from`, `subject` and `text` in the `email.received` event. If
  Resend sends only metadata, the desk must fetch the body from Resend's API. Check at go-live.

## End-to-end test (nothing real)

```sh
VOLENT_PROOF_IMAGE=/path/to/company-fleet.raw ./e2e.sh
```

It boots a private proof volary, starts the fixture directory (`fixture-site/`, three made-up
companies on `.example` domains), `fake_resend.py` and the desk with a test clock, and drives five
simulated days (`e2e.py`): the prospector's schedule fires, prospects are saved, a guessed email
and an off-list source are refused, lines and drafts are written, a bad draft is refused, the sender
sends nothing before an approval, an unapproved send and a wrong-sha approval are refused, the two
approved emails go and the cap (2 in the test) holds, a draft from day 1 approved on day 2 goes on
day 2, a forged unsubscribe link and a forged webhook are refused, one prospect unsubscribes,
another replies asking for a call, one follow-up is drafted after four days and goes only after
approval, a second run drafts nothing, a $0 budget refuses a run, the digest reaches the fake
inbox, and the CRM exports as CSV. The signed record is then verified with `tools/verify-record`.

The model is the scripted test model (`script.json`, made by `gen_script.py`): no key, no cost,
token counts are bytes/4 estimates. Resend keys are random strings made for the run.

## Going live

See `RUNBOOK.md` (compliance and daily operation). The go-live script that asks for the Resend key
and the model key with hidden prompts is kept with VOLENT's launch files, not in this repository.
