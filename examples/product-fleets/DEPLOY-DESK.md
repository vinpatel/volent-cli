# The fleet desk on Control's Fly machine (plan, not deployed)

Vin chose (2026-12-27) to run the desk on the machine Control already has on Fly, with its `/data`
volume: no new machine, no new spend, no database in the volary image. This is the plan; nothing
here has been changed in Control or deployed.

## Why the same machine

A Fly volume attaches to one machine, and Fly process groups get machines of their own (a second
machine is a new cost). So the desk runs as a second process inside Control's existing machine,
keeps its files under `/data/fleet/` (next to Control's own `/data`), and is reached through
Control's existing HTTPS service.

## Changes in the Control repository (one small commit, reviewed before deploy)

1. **Runner image** (`control/Dockerfile`, runner stage): add `python3-minimal` (about 25 MB; the
   desk uses only the standard library) and copy the desk:

   ```dockerfile
   RUN apt-get update -y && apt-get install -y --no-install-recommends python3-minimal && rm -rf /var/lib/apt/lists/*
   COPY fleet-desk/fleet_desk.py fleet-desk/desk.json /app/desk/
   COPY fleet-desk/products/ /app/desk/products/
   ```

   For the AEOrank prospect scan, also install Node and aeorank-cli **0.1.2 or newer**, and copy
   the gate preload. 0.1.1 (the current npm release) always scores Sitemap Presence 0 (aeorank
   #33), so the desk refuses it and records every scan as failed with
   `cli_version_has_known_scoring_bug`. Until 0.1.2 is published, build it from aeorank `main`
   (`pnpm --filter aeorank-cli build`) and copy `packages/cli/` (its `package.json` and `dist/`):

   ```dockerfile
   RUN apt-get update -y && apt-get install -y --no-install-recommends nodejs && rm -rf /var/lib/apt/lists/*
   COPY fleet-desk/aeorank-cli/ /opt/aeorank-cli/          # packages/cli from aeorank main: package.json + dist/
   COPY fleet-desk/aeorank_gate.mjs /app/desk/
   ```

   `desk.json` then sets `"prospect_scanner": {"node": "node", "cli": "/opt/aeorank-cli/dist/index.js"}`
   (once 0.1.2 is on npm: `npm install --prefix /opt/aeorank-cli aeorank-cli@0.1.2` and
   `.../node_modules/aeorank-cli/dist/index.js`). Missing or too old: every scan is recorded as
   failed and drafts carry no score line.

   `fleet-desk/` is filled by the release script from `examples/product-fleets/` at a pinned
   commit (`desk/fleet_desk.py`, `desk/aeorank_gate.mjs`, `products/*.json`) plus the `desk.json` that
   `fleets-go-live.sh` writes, so the Control repo carries no example code.

2. **Start script** (`/app/bin/start-with-desk`, new; becomes the image `CMD`): starts the desk
   on `127.0.0.1:4091` (loopback only), restarts it if it exits, and then `exec`s Control:

   ```sh
   #!/bin/sh
   mkdir -p /data/fleet && chmod 700 /data/fleet
   ( while true; do python3 -I /app/desk/fleet_desk.py serve --data /data/fleet \
       --config /app/desk/desk.json --port 4091 --bind 127.0.0.1; sleep 5; done ) &
   exec /app/bin/control start
   ```

3. **Routing** (Control, one plug before the router): requests whose host is `desk.volent.dev`
   are proxied to `http://127.0.0.1:4091` with the method, path, query, body and these headers
   only: `authorization`, `content-type`, `svix-*`, `webhook-*`, `stripe-signature`. Body limit
   256 KiB (the desk's own limit). Everything else continues to Control as today. Fly's
   `http_service` keeps its single internal port (8080).

4. **DNS and TLS:** `desk.volent.dev` CNAME to the Control app and `fly certs add desk.volent.dev`.
   Done by Vin at go-live (not created here).

## Secrets (Fly secrets, set by `fleets-go-live.sh` through stdin, never on a command line)

`FLEET_DESK_ADMIN_TOKEN`, `FLEET_DESK_DIGEST_TOKEN`, `FLEET_DESK_LINK_SECRET`,
`FLEET_DESK_RESEND_KEY`, and for each product `P` in {OPTOUTLY, AEORANK}: `FLEET_P_AGENT_TOKEN`,
`FLEET_P_RESEND_WEBHOOK_SECRET`, `FLEET_P_STRIPE_WEBHOOK_SECRET`, `FLEET_P_USAGE_HOOK_SECRET`.
Control does not read them; the start script's child process inherits them.

## Operating it

- **Backups:** `/data/fleet/<product>/state.json` (atomic writes) and `events.jsonl` (append
  only). They are included in the volume snapshots Fly already takes of `control_data`.
- **Export:** `GET https://desk.volent.dev/admin/<product>/export.csv` with the admin token.
- **Rollback:** deploy the previous Control image; the desk's files stay on the volume.
- **Memory:** the desk is one Python process (about 20 MB). The machine has 512 MB.
- **Health:** `GET https://desk.volent.dev/` answers `{"service": "volent-fleet-desk", ...}`.
