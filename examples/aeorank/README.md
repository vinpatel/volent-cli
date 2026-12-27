# AEOrank on VOLENT

AEOrank scores websites for AI answer engines and writes the files that fix
them (llms.txt, robots rules, schema). Here its daily work runs as two VOLENT
agents on one volary. AEOrank's site, dashboard, CLI, GitHub Action and GitHub
App stay where they are.

| Agent | Model config | Schedule (production) | What it does | Held for approval |
|---|---|---|---|---|
| `aeorank-scan` | `aeorank-haiku` | daily 06:17 UTC | Scores each configured site through AEOrank's scan endpoint and answers with the scores and the change since the last scan | none |
| `aeorank-fix` | `aeorank-haiku` | daily 06:47 UTC | Takes the next fix AEOrank drafted from the latest scan and opens it as a GitHub pull request | `github_create_branch`, `github_open_pr` |

The digest goes daily at 07:30 UTC to AEOrank's digest endpoint, which adds
each site's score change and the fix pull requests opened.

## Why the scan runs in AEOrank's backend, not on the volary

A volary runs no host code: there is no shell and no Node (locked decision 6),
so the scanner, which is TypeScript, cannot run here. Code compiled to WASM
could, but this image has no component signing key and no way to install one,
so it accepts no WASM component. Fetching the pages with `http` tools and
handing them to a scorer would move every page through the model twice (a CLI
scan reads up to 200 pages), and a model copying HTML is not byte-exact.

So `scan_site` calls `POST /api/volent/v1/scan` in AEOrank's backend. That runs
the same `scan()` as `aeorank-cli scan`, and the e2e run checks that the scores
are identical. The volary's egress gate reaches only AEOrank's API host, GitHub's
API host and the model. The full reasoning is in the VOLENT repo,
`design/company-fleet/aeorank-on-volent.md`.

## Rules this example keeps

- **No real pull request or token in the test.** GitHub is `fake_github.py`, a
  small server backed by throwaway bare git repos in the run directory. It
  answers the five GitHub calls the fix agent makes, and it refuses a request
  with no User-Agent, as GitHub does. The tokens are random strings made for
  the run and deleted after it.
- **Approvals.** Creating the branch and opening the pull request each wait for
  a person. Blob, tree and commit objects can't be seen until a branch points
  at them.
- **Secrets stay in the vault.** `aeorank_volent_token`, `aeorank_digest_token`
  and `github_token` are each bound to one host. Agents name them, and the gate
  adds the header.
- **Only listed sites.** AEOrank's endpoint scans and fixes only the sites in
  `AEORANK_VOLENT_SITES`. The scan tool's `site` parameter is an enum of the
  same list.
- **Scripted model by default.** It needs no key and costs nothing. Its token
  counts are bytes/4 estimates, priced at Anthropic's list prices.

## End-to-end run

```sh
VOLENT_PROOF_IMAGE=/path/to/company-fleet.raw AEORANK_DIR=/path/to/aeorank ./e2e.sh
```

`AEORANK_DIR` is an AEOrank checkout on branch `feat/volent` with two builds:
`pnpm --filter @aeorank/volent build`, which makes the standalone
`dist/serve.js`, and `pnpm --filter aeorank-cli build`.

The script boots a private proof volary and starts AEOrank's standalone server
(the same handler as the Next.js route), the fake GitHub and `tools/proofrig`.
proofrig is the TLS + HTTP/2 front, and it also serves the scripted model.
`e2e.py` then:

1. provisions the volary: three secrets, the `aeorank-haiku` model, prices,
   dollar budgets, the digest, and the two agents on compressed 5-minute
   schedules;
2. waits for both schedules to fire on the volary's own clock;
3. runs `aeorank-cli scan` on each site right after the scheduled scan run, and
   requires the same score, grade, all 36 dimension scores and the same pages;
4. approves the two held GitHub calls as the stand-in person, after checking
   that each one targets the fix's own repo. It then checks that the fake
   GitHub got no branch and no pull request before each approval, and that the
   commit really exists in the throwaway repo;
5. runs a second scan, then a run with a $0 budget, which must be refused with
   `409 budget_exhausted`;
6. sends the digest and requires AEOrank to have added score changes for every
   site;
7. reads the ledger and the rig's token counts, and turns them into an
   estimated model cost per scan;
8. writes `runs/<time>/results.json`.

`e2e.sh` then fetches the signed record with a fresh nonce and checks it with
`tools/verify-record`.

Sites scanned (public): https://aeorank.dev, https://volent.dev and
https://sumhealth.org (the daily demo scan's target).
