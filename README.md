# udcli - Unidroid CLI

Submit robotics models (VLAs, WAMs, world models) to [Unidroid](https://unidroid.ai) challenges,
manage your account, evaluate locally and use BenchHub.

```bash
pip install unidroid-cli            # core
pip install "unidroid-cli[wallet]"  # needed for submit / register-coldkey
```

Env: `UNIDROID_API_URL` (`https://api.unidroid.ai`), `UNIDROID_API_KEY`, `UNIDROID_HOME` (`~/.unidroid`),
`UNIDROID_CACHE_DIR` (`~/.unidroid/bench-cache`), `HF_TOKEN`.

## Miner quick start

```bash
udcli login                                   # optional: save an API key from unidroid.ai/account/api-keys
udcli account balance --api-key unidroid_...  # or pass the key on any command; overrides login
udcli hf set-token                            # read-only HF token for validators
udcli account register-coldkey --wallet miner
udcli account remove-coldkey <ss58>           # or: --wallet miner
udcli account balance                         # shows the address to send TAO to
# After transferring TAO from that coldkey:
udcli account claim 9092713-0006              # extrinsic id from the block explorer

udcli challenge list
udcli challenge show pi05-libero-s1
udcli check --challenge pi05-libero-s1 --hf-repo you/pi05-libero --revision main
udcli eval local --challenge pi05-libero-s1 --hf-repo you/pi05-libero   # docker + GPU, same sandbox as validators
udcli submit --challenge pi05-libero-s1 --hf-repo you/pi05-libero --revision main \
             --wallet-name miner --wallet-hotkey default
udcli submissions
udcli challenge leaderboard pi05-libero-s1
```

`--api-key` and `--api-url` work on every command, before or after the subcommand. They apply only to
that run, so you can use another account without `udcli login` and without replacing the saved key.
`UNIDROID_API_KEY` does the same when the flag is omitted.

`submit` pins the revision to a commit SHA, hashes the manifest, shows terms and fee, and signs with
your **hotkey**. Keep that commit available and unchanged until Review ends, or you're disqualified.
Winners are copied to Unidroid's HF org before payout.

## BenchHub

```bash
udcli bench list [--model-family pi05] [--visibility public]
udcli bench info libero-spatial
udcli bench download libero-spatial[@1.0.0]     # sha256-verified, cached
udcli bench upload ./my-bench --visibility private [--thumbnail cover.png]   # team role
udcli bench link franka-tabletop-v13 --manifest bench.yaml --visibility private   # team role, Nepher EnvHub
udcli bench status
udcli bench cache list | info | clear [id]
```

A version is either uploaded to R2 or linked from the Nepher EnvHub. `bench link` takes an EnvHub environment
id and a BenchHub `manifest.yaml` (or its folder); the bundle stays on EnvHub and the server pins its current
sha256. Downloads work the same for both: the API checks access and returns a short-lived URL, and EnvHub bundles
are streamed through the Unidroid API. You never need a Nepher API key.

- **Public**: any logged-in user.
- **Private**: validators and the uploading team, only during the active window (UTC). Never miners.
- **Admins**: always.

A bundle needs `manifest.yaml` with `id`, `name`, `version`, `category`, `model_families`, `format`,
`description`. Optional: `robot` (for example `franka-panda`) and `robot_type` (any string, for example
`arm` or `humanoid`). Versions are immutable.

## Other commands

`whoami`, `logout`, `account ledger|claim`, `account remove-coldkey`, `account api-keys list|create|revoke`, `hf status|remove`.
List commands accept `--json`.

## Development

```bash
pip install -e ".[dev]"
pytest
```

`tests/protocol_vectors.json` is copied from `unidroid-backend`. `tests/test_backend_e2e.py` runs
against the real backend when it's installed alongside, and is skipped otherwise.
