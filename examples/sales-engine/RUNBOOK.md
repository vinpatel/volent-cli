# Sales engine runbook

For the person who runs the sales engine. This is not legal advice; have a lawyer check it before
sending at volume, and again before emailing a new country.

## Daily

1. **Morning (after 07:20 UTC).** First emails and follow-ups are drafted and waiting in the
   desk's outbox. Nothing has been sent.
2. **Whenever you have time.** Open each review link in the daily digest (or list the outbox with
   the desk's admin API). Approve only if the person is a real fit, the personal line is true and
   the email is one you would write yourself. Reject anything else. There is no deadline: a draft
   waits until you decide. The sender sends approved emails within 15 minutes, up to the daily cap;
   what is over the cap goes the next day.
3. **Digest.** Read it: sent, replies, meetings asked, unsubscribes, spend, and the drafts waiting
   for you. Answer replies yourself, from your own inbox.

Stop everything: set the sender's budget to $0 (`PUT /v1/system/budgets`) or delete the sender
agent. Approved emails stay in the outbox and nothing is sent. Export the CRM any time: `GET /api/export.csv` on the desk (admin token)
or `python3 -I desk/sales_desk.py export --data /data/sales`.

## Setup decisions

- **Sending domain.** Use a sub-domain only for outreach, such as `outreach.volent.dev`, so a
  complaint or a block cannot hurt mail from `volent.dev`. Set SPF, DKIM (Resend gives the records)
  and a DMARC policy on the sub-domain. Start slowly: 5 to 10 a day for the first two weeks, then
  up to the cap of 20.
- **Reply address.** A real inbox you read. Unsubscribe replies are honoured by the desk, but you
  must also honour any you see yourself.
- **Postal address.** Required. The desk refuses to draft until it is set. A registered PO box or a
  commercial mail receiving agency address is acceptable under CAN-SPAM.

## Compliance notes

### CAN-SPAM (United States)

Applies to all commercial email, including B2B. Every email from this engine must, and does:

- use accurate From, Reply-To and routing information (your name, your sub-domain);
- use a subject that is not misleading (the writer's rules and your approval);
- identify itself as an advertisement where needed; a plain one-to-one sales note that is clearly
  from a company selling something meets this in practice, but do not disguise it;
- include a valid physical postal address (the desk's footer);
- include a clear way to opt out (the footer's link and "reply unsubscribe", and the
  `List-Unsubscribe` one-click header);
- honour an opt-out within 10 business days (the desk honours it at once, for good), never sell
  or transfer the address, and never ask for more than an email reply or one page visit to opt out.

You remain responsible for what is sent on your behalf.

### GDPR (EU and UK) for B2B outreach

- **Lawful basis: legitimate interest (Article 6(1)(f)).** Record the balancing test once: the
  interest (offering a relevant business product to businesses that publicly offer related
  services), the need (no less intrusive way to reach them), and the balance (business contact
  data they published themselves, one email and at most one follow-up, opt-out honoured at once).
- **Use business contact data only.** Generic role addresses published by the company (hello@,
  info@, team@) are preferred. Never guess or build a personal address. The desk enforces that
  every address is written on its public source page.
- **ePrivacy rules differ by country.** Some EU countries (for example Germany) require prior
  consent even for B2B email to named people, and many treat emails to individual employees as
  personal data. Until checked per country, email only generic company addresses, and do not email
  businesses in Germany, Austria or other strict-consent countries. The UK (PECR) allows B2B email
  to corporate subscribers with an opt-out.
- **Transparency (Article 14).** Tell the person where you got their data. The footer says the
  company is listed at the source URL. Keep a short privacy notice on the site that names the
  sales engine, the data kept (name, business email, source URL, send and reply dates), the
  retention, and how to object.
- **Retention.** Delete prospects who did not reply after 12 months; keep the suppression list
  (address and date only) so they are never emailed again.
- **Rights.** Answer access and deletion requests within one month. The CSV export is the record.

### Scraping and site terms

- Read only public pages, on hosts listed in the manifest and in the desk's `source_hosts`.
- Before adding a source, read its terms of service and robots.txt. If the terms forbid automated
  access or using listings for marketing, do not add it.
- One request per page, at a human pace, no logins, no CAPTCHAs, no paywalls, no hidden APIs.
- Keep the source URL for every prospect (the CRM does) so you can show where data came from.
- Directory contact forms are for people: do not have agents submit them.

## What the engine never does

- Send without a person's approval of that exact email (the approval is bound to its sha256).
- Email an address that unsubscribed, bounced or complained.
- Follow up more than once, or after any reply.
- Use the phrases "better than" or "fully autonomous", name competitors or partners, or state a
  number that is not measured and dated.
