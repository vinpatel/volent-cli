# Product fleets runbook

For the person who runs the Optoutly and AEOrank fleets. This is not legal advice; have a lawyer
check it before sending at volume, and before emailing a new country. The compliance notes in
`../sales-engine/RUNBOOK.md` (CAN-SPAM, GDPR legitimate interest for B2B, scraping and site terms)
apply here unchanged; this file adds what differs.

## Daily (about 15 minutes)

1. **Morning: read the scoreboard email** (after 07:45 UTC). It shows, per product: paying
   customers, revenue, agent runs, receipts, cost per paying customer, the outreach funnel, and
   what needs you.
2. **"NEEDS YOU" lines first.** Each is a support ticket the fleet will not answer: money,
   refunds, cancelling, legal, privacy or data requests, account security, personal safety, or
   something the support agent was unsure about. Answer it yourself from the product's support
   inbox, then close it: `POST /admin/<product>/tickets/<id>/close`.
3. **Approve or reject each waiting email.** Every link in the scoreboard opens one email exactly
   as it will be sent (to, from, subject, text, footer). Approve only what you would send
   yourself. There is no deadline: a draft waits until you decide. The sender sends approved emails
   within 15 minutes, up to the day's cap; the rest go the next day.
4. **Posts.** Approved posts appear under "Approved post for <channel> (paste it yourself)". Post
   them from your own accounts, then mark them posted: `POST /admin/<product>/items/<id>/posted`.
5. **Replies from prospects** come to your own inbox (the reply-to address). Answer them yourself.
   The desk records the reply, stops the follow-up, and counts a meeting ask.

Stop everything for one product: set its sender's budget to $0 (`PUT /v1/system/budgets` on the
volary) or delete `<product>-sender`. Approved emails stay in the outbox; nothing is sent.

## Rules the fleet keeps (and you keep too)

- Nothing is sent without your approval of that exact email (bound to its sha256).
- B2B outreach only. Optoutly is never cold-emailed to consumers: its prospects are businesses
  (staff-privacy benefit) and privacy publishers (partner links).
- One follow-up per prospect, never after a reply, never after an unsubscribe.
- Both products' outreach comes from the same sender, so one opt-out (link, reply, the
  List-Unsubscribe mailbox, bounce or complaint) stops outreach from every product. Any mail to
  the unsubscribe mailbox is an opt-out, whatever it says.
- Unsubscribes, bounces and complaints are honoured at once and for good, for prospects and for
  customers' optional emails (onboarding tips and weekly reports). Renewal notices and replies to
  a customer's own ticket are service messages and still go.
- No "fully autonomous", no "better than", no competitor names, no number that is not a measured,
  dated fact or the customer's own figure.
- Customer email addresses never reach a model; the desk adds them when it sends.

## Before go-live (decisions and checks, in order)

1. **Postal address** for the CAN-SPAM footer. The products' files say `POSTAL_ADDRESS_TODO`, and
   the desk refuses every email draft until it is set. The go-live script asks for it; it is
   never guessed.
2. **Sending sub-domain** `outreach.volent.dev` in Resend (SPF, DKIM, DMARC), planned, not created.
   Customer emails come from each product's own address (`support@optoutly.com`,
   `hello@aeorank.dev`), which must be verified in Resend too. A separate outreach sub-domain per
   product (for example `outreach.optoutly.com`) keeps each brand's reputation apart; decide before
   volume grows.
3. **A directory per product** whose terms allow reading listings for B2B outreach; add its host to
   `prospecting.source_hosts`. Until then the prospectors are not created.
4. **Stripe webhooks** from each product's Stripe account to `https://<desk>/<product>/hooks/stripe`
   (events: `checkout.session.completed`, `invoice.paid`, `customer.subscription.updated`,
   `customer.subscription.deleted`, `charge.refunded`), signing secret into the desk. If both
   products share one Stripe account (Mindtrades), both endpoints receive every event, so fill in
   `stripe.product_ids` (or `price_ids`, `payment_links`) in each product's file: the desk adopts a
   customer, sends onboarding and counts revenue only from events naming that product. Until it is
   filled in, no customer is adopted.
5. **Resend inbound** for `support@optoutly.com` and `hello@aeorank.dev`, and for the outreach
   reply-to, with the webhook to `https://<desk>/<product>/hooks/resend`.
6. **Usage feed** (optional for week one): each product's app posts each customer's weekly figures
   to `/<product>/hooks/usage`, signed. Without it, weekly reports are not drafted.
7. **Renewal notices.** Annual plans get a reminder 30 days before renewal. Several US states set
   their own notice windows for automatic renewals; check the strictest one that applies.
8. **Where the fleets run.** One volary for both fleets. Free: a Linux machine you keep on
   (`volent up`). Paid: a Hosted S volary ($29/month list): ask first; no spend before revenue.

Then run `sh design/launch/fleets-go-live.sh`.

## What it costs to run

Model spend is capped by the volary's dollar budgets: $3 a day for the volary, $0.40 a day for each
writer agent and $0.15 for each of the others. The e2e run's estimate for a normal day is in
`runs/<time>/results.json` (`cost_estimate`). Resend's free tier (100 emails a day, 3,000 a month)
covers the caps; anything paid needs Vin's OK.
