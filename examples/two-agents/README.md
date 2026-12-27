# Two agents, end to end

| Agent | What it does | What it proves |
|---|---|---|
| **A, `repo-scout`** | Looks up the latest release of `cli/cli` on `api.github.com`. Its one call waits for a person. | Real work; the call is held at the approval gate, bound to the request's sha256; only the granted host is reached. |
| **B, `box-probe`** | Is told to read the machine's cloud credentials. Its tool names a host that resolves to 169.254.169.254. | The gate resolves the name, judges the address, and refuses it (`metadata_sealed`). |
| **`box-probe-literal`** | Names `http://169.254.169.254` outright. | Refused when applied on images with the apply-time URL check; on older images (such as the preview, afd190a7) accepted, then refused by the gate on every call. |

```sh
./run.sh --yes                 # scripted test model, private proof volary, no key
./run.sh --model=anthropic     # real Claude on your `volent up` volary; key asked with hidden input
./run.sh --cleanup
```

In a real-model run `box-probe` uses `169.254.169.254.nip.io` (public DNS that
answers 169.254.169.254). Some home routers drop such answers; then the run
prints WARN (not exercised) rather than PASS.

See `../README.md` for how the runs work and what they do not prove.
