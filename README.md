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
udcli submissions show 42                     # each validator's status, score, error; episodes by benchmark
udcli submissions show 42 --compare udcli-eval-pi05-libero-s1-<ts>/out/results.json
udcli challenge leaderboard pi05-libero-s1
```

`--api-key` and `--api-url` work on every command, before or after the subcommand. They apply only to
that run, so you can use another account without `udcli login` and without replacing the saved key.
`UNIDROID_API_KEY` does the same when the flag is omitted.

`eval local` runs the public eval config on the challenge's public benchmarks in the validator sandbox.
`submissions show --compare` puts that local `results.json` next to what validators reported: the score, the
success rate per benchmark and task, and whether your run used the same eval config (by sha256).

`submit` pins the revision to a commit SHA, hashes the manifest, shows terms and fee, and signs with
your **hotkey**. Keep that commit available and unchanged until Review ends, or you're disqualified.
Winners are copied to Unidroid's HF org before payout.

## BenchHub

```bash
udcli bench list [--model-family pi05] [--visibility public]
udcli bench info libero-spatial
udcli bench download libero-spatial     # sha256-verified, cached
udcli bench upload ./my-bench --visibility private [--thumbnail cover.png]   # team role
udcli bench link franka-tabletop-v13 --visibility private   # admin, Nepher EnvHub
udcli bench status
udcli bench cache list | info | clear [id]
```

A benchmark is either uploaded to R2 or linked from the Nepher EnvHub. `bench link` is admin only: it takes an
EnvHub environment id, and the server reads that bundle's `manifest.yaml` as the BenchHub record. The bundle
stays on EnvHub and the server pins its current sha256. Downloads work the same for both: the API checks access
and returns a short-lived URL, and EnvHub bundles are streamed through the Unidroid API. You never need a Nepher
API key.

- **Public**: any logged-in user.
- **Private**: validators and the uploading team, only during the active window (UTC). Never miners.
- **Admins**: always.

A bundle needs `manifest.yaml` with `id`, `name`, `category`, `format`,
`description`. Optional: `robot` (for example `franka-panda`) and `robot_type` (any string, for example
`arm` or `humanoid`). Put any revision in the id. A benchmark id is immutable.

## Other commands

`whoami`, `logout`, `account ledger|claim`, `account remove-coldkey`, `account api-keys list|create|revoke|delete`, `hf status|remove`.
List commands accept `--json`.

## Development

```bash
pip install -e ".[dev]"
pytest
```

`tests/protocol_vectors.json` is copied from `unidroid-backend`. `tests/test_backend_e2e.py` runs
against the real backend when it's installed alongside, and is skipped otherwise.
