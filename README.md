# udcli - Unidroid CLI

Command line for [Unidroid](https://unidroid.ai): submit robotics models (VLAs, WAMs, world models) to
challenges, manage your account, evaluate locally and use BenchHub.

```bash
pip install unidroid-cli            # core
pip install "unidroid-cli[wallet]"  # + bittensor-wallet, needed for submit / register-coldkey
```

Configuration: `UNIDROID_API_URL` (default `https://api.unidroid.ai`), `UNIDROID_API_KEY`, `UNIDROID_HOME`
(default `~/.unidroid`), `UNIDROID_CACHE_DIR` (default `~/.unidroid/bench-cache`), `HF_TOKEN`.

## Miner quick start

```bash
udcli login                                   # paste an API key from unidroid.ai/account/api-keys
udcli hf set-token                            # read-only HF token; validators use it to pull your repo
udcli account register-coldkey --wallet miner # prove coldkey ownership (signs a one-time nonce)
# transfer TAO from that coldkey to the platform address shown by:
udcli account balance

udcli challenge list
udcli challenge show pi05-libero-s1
udcli check  --challenge pi05-libero-s1 --hf-repo you/pi05-libero --revision main
udcli eval local --challenge pi05-libero-s1 --hf-repo you/pi05-libero      # needs docker + GPU; same sandbox (and split stages) as validators
udcli submit --challenge pi05-libero-s1 --hf-repo you/pi05-libero --revision main \
             --wallet-name miner --wallet-hotkey default
udcli submissions
udcli challenge leaderboard pi05-libero-s1
```

`submit` pins the revision to a commit SHA, hashes the file manifest, shows the publication terms and fee,
signs the payload with your **hotkey** and posts it. Your model stays in your Hugging Face repo: keep that
commit available and unchanged until Review ends, or the submission is disqualified. Approved winners are
copied to Unidroid's public Hugging Face org before rewards are paid.

## BenchHub

```bash
udcli bench list [--model-family pi05] [--visibility public]
udcli bench info libero-spatial                 # visibility, active window, whether you can download now
udcli bench download libero-spatial[@1.0.0]     # sha256-verified, cached
udcli bench upload ./my-bench --visibility private [--thumbnail cover.png]   # team role
udcli bench status
udcli bench cache list | info | clear [id]
```

Access rules:

- **Public**: any logged-in user.
- **Private**: validators and the uploading team, only inside the admin-set active window (UTC).
  Miners never. After the window, the bundle stays locked until an admin republishes it as public.
- **Admins** can always download.

A bundle folder must contain `manifest.yaml` with `id`, `name`, `version`, `category`, `model_families`,
`format` and `description`. Versions are immutable; bump `version` to publish changes.

## Other commands

`udcli whoami`, `udcli logout`, `udcli account ledger`, `udcli account api-keys list|create|revoke`,
`udcli hf status|remove`. Add `--json` to list commands for machine-readable output.

## Development

```bash
pip install -e ".[dev]"
pytest
```

`tests/protocol_vectors.json` is copied verbatim from `unidroid-backend` and pins the signing format.
`tests/test_backend_e2e.py` runs the CLI against the real backend in-process when `unidroid-backend` is
installed in the same environment; it is skipped otherwise.
