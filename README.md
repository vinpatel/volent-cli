# volent

**Run AI agents in a sealed volary hosted by VOLENT, and steer them from your terminal. Free on your own machine, no sign-up; hosted for teams from $29/month.**

A volary is a sealed virtual machine for AI agents: they work inside a locked box, can't send
anything to a site you haven't allowed, wait for your OK before risky steps like payments, pick up
where they stopped after a crash, and leave a signed record of every run that you can check.

## Install

```sh
curl -fsSL https://github.com/vinpatel/volent-cli/releases/latest/download/install.sh | sh
```

That downloads the `volent` program (about 3 MB; 18 MB on an Apple Silicon Mac, which also carries
QEMU for the legacy local mode), checks it against `SHA256SUMS`, and runs
`volent login`, which opens your browser to sign in (free). Nothing needs administrator rights.

On Omarchy, use the [bar plugin](https://github.com/vinpatel/omarchy-volent) instead.

## Use

```
volent login                         sign in (free)
volent status                        your volaries, and what is waiting for you
volent agent apply agent.json        send an agent to your volary
volent agent run <name>              start a run
volent run logs <name>               what it did, step by step
volent approvals                     what is waiting for your OK
volent approve <name> | deny <name>  decide, bound to exactly what was shown
volent record get                    fetch a fresh signed record and check it here
volent model set anthropic claude-sonnet-5-5   the key is asked for, never shown
```

An agent file is JSON:

```json
{"name": "invoice-triage", "instructions": "Sort new invoices and post a summary.",
 "provider": "anthropic", "model": "claude-sonnet-5-5", "use_loop": true,
 "tools": [{"name": "post_slack", "method": "POST",
            "url": "https://hooks.slack.com/services/...", "needs_approval": true}]}
```

## Legacy: run the volary on your own computer

`volent setup --local` (or `volent up --local`) gets the signed image through your VOLENT account
service, verifies it, and runs it here under QEMU (KVM on Linux, emulation on Apple Silicon with
QEMU included). No sign-in is needed. `volent help --local` lists these commands.

## What it checks

Every start verifies the image before it boots: the manifest's ed25519 signature against the
VOLENT key built into `volent`, then the disk's sha256 against the signed manifest. A mismatch is
refused and nothing boots. Downloads are HTTPS only, and an older image never replaces a newer one.
`volent record verify`
checks a volary's signed record the same way, here, without trusting the account service.
The image you download is "slim": one of its two update slots, plus a small recipe to rebuild the
other. The rebuilt disk must match the same signed sha256.

A volary keeps its data. `volent down` stops it and `volent up` starts it again on its own disk,
with its vault, journal, agents and settings as they were (its pinned base must still match the
sha256 it was verified with). Only `volent reset` deletes a volary, and it asks you to type
`delete` first (`--yes` where there is no terminal).

A volary made by another tool can be steered too: `volent attach <node dir>` makes `up`, `down`,
`status`, `logs`, `agent ... --local` and Control (through `volent link`) act on it; `volent
detach` goes back. `--dir <node dir>` does the same for one command.

The running VM keeps its control API on 127.0.0.1 only. Linking to your account (`volent link`)
connects out from this machine; nothing connects in.

## Remove

```sh
volent down
volent reset      # deletes the volary's data; asks first
rm -rf ~/.local/lib/volent ~/.local/bin/volent
```

Images and state live in `~/Library/Application Support/Volent` on a Mac and in
`~/.local/share/volent` and `~/.local/state/volent` on Linux.

## Licences

`volent` is MIT licensed. The Apple Silicon download includes QEMU (GPL-2.0) and the libraries it
loads, unmodified; their complete source is attached to each release as
`volent-qemu-macos-sources.tar`. The preview image is signed with development keys and is for
trying VOLENT, not for production.
