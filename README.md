# volent

VOLENT runs AI agents in a sealed VM where nothing leaves except to sites you allowed, risky steps wait for a person's OK, and every run ends with a signed record you can verify. Free on your own machine, no sign-up; hosted for teams from $29/month.

## What you get

- **A sealed VM on your Mac or Linux PC.** Agents work inside it, and the only way out is a gate that refuses every site you haven't allowed.
- **A person's OK before risky steps.** Actions you mark as risky, such as payments, wait until someone approves them.
- **A signed record of every run.** Each run ends with a record anyone can verify offline. The image itself is signature-checked before every start.

## Quick start

```sh
curl -fsSL https://github.com/vinpatel/volent-cli/releases/latest/download/install.sh | sh
volent up
```

The installer sets everything up the first time; after that, `volent up` starts it and `volent down` stops it.

Learn more at [volent.dev](https://volent.dev). Proof: every run is signed; see [volent.dev](https://volent.dev/benchmarks/).
Hosted for teams: [volent.dev/pricing](https://volent.dev/pricing/).

## Install

```sh
curl -fsSL https://github.com/vinpatel/volent-cli/releases/latest/download/install.sh | sh
```

That downloads 18 MB on an Apple Silicon Mac (the program plus QEMU) or 3 MB on Linux, checks it against
`SHA256SUMS`, and runs `volent setup`, which downloads the 63 MB signed image, verifies it, and
starts it. Nothing needs administrator rights, except adding QEMU through your package manager on
Linux, which the installer asks about first.

| Computer | How it runs | Status |
|---|---|---|
| Linux PC (x86_64) | KVM, full speed | tested: healthy in about 7 s |
| Mac, Apple Silicon | emulation, QEMU included | tested: healthy in about 14 s; agents run slower than on a PC |
| Mac, Intel | Hypervisor.framework, QEMU from Homebrew (`brew install qemu`) | not tested yet |
| Linux, ARM | emulation, QEMU from your package manager | not tested yet |
| Windows | | coming next |

On Omarchy, use the [bar plugin](https://github.com/vinpatel/omarchy-volent) instead.

## Use

```
volent setup     first run: fetch the image, start it, link your account
volent up        verify the signed image and start it
volent status    is it running, and what it says
volent logs -n 50
volent down      stop it and throw its scratch disk away
volent link      see and control it from your free account (coming soon)
```

## What it checks

Every start verifies the image before it boots: the manifest's ed25519 signature against the
VOLENT key built into `volent`, then the disk's sha256 against the signed manifest. A mismatch is
refused and nothing boots. Downloads are HTTPS only, and an older image never replaces a newer one.
The image you download is "slim": one of its two update slots, plus a small recipe to rebuild the
other. The rebuilt disk must match the same signed sha256.

The running VM keeps its control API on 127.0.0.1 only. Linking to your account (coming soon)
connects out from this machine; nothing connects in.

## Remove

```sh
volent down
rm -rf ~/.local/lib/volent ~/.local/bin/volent
```

Images and state live in `~/Library/Application Support/Volent` on a Mac and in
`~/.local/share/volent` and `~/.local/state/volent` on Linux.

## Licences

`volent` is MIT licensed. The Apple Silicon download includes QEMU (GPL-2.0) and the libraries it
loads, unmodified; their complete source is attached to each release as
`volent-qemu-macos-sources.tar`. The preview image is signed with development keys and is for
trying VOLENT, not for production.
