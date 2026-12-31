<div align="center">

<a href="https://unidroid.ai">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Unidroid-AI/.github/main/profile/assets/logo-horizontal-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/Unidroid-AI/.github/main/profile/assets/logo-horizontal-light.svg">
    <img alt="Unidroid" src="https://raw.githubusercontent.com/Unidroid-AI/.github/main/profile/assets/logo-horizontal-light.svg" width="320">
  </picture>
</a>

### udcli: the Unidroid CLI

Submit robot brains to Unidroid challenges, manage your account, and use BenchHub.

[**Website**](https://unidroid.ai) &nbsp;|&nbsp; [**Challenges**](https://unidroid.ai/challenges) &nbsp;|&nbsp; [**Docs**](https://unidroid.ai/docs) &nbsp;|&nbsp; [**Discord**](https://discord.gg/t9bffmszS4) &nbsp;|&nbsp; [**X**](https://x.com/UnidroidAI)

</div>

---

## Install

```bash
pip install unidroid-cli            # core
pip install "unidroid-cli[wallet]"  # needed for submission submit
pip install "unidroid-cli[fund]"    # needed for account fund (signs TAO and gamma transfers with your wallet)
```

| Env var | Default |
|---|---|
| `UNIDROID_API_URL` | `https://api.unidroid.ai` |
| `UNIDROID_API_KEY` | none |
| `UNIDROID_HOME` | `~/.unidroid` |
| `UNIDROID_CACHE_DIR` | `~/.unidroid/bench-cache` |
| `HF_TOKEN` | none |

Credentials in `~/.unidroid/credentials.json` are written atomically and limited to your user. `--api-key` and
`--api-url` work on every command and apply to that run only. List commands accept `--json`. Irreversible commands
ask first; pass `--yes` / `-y` to skip.

## Commands

`udcli <group> -h` lists what a group can do.

| Group | Commands | For |
|---|---|---|
| `auth` | `login`, `logout`, `whoami`, `keys`, `hf` | Identity, API keys, Hugging Face read token |
| `account` | `balance`, `deposit`, `deposits`, `fund`, `ledger` | USD balance, adding funds (TAO, SN131 gamma, USDC on Base) |
| `challenge` | `list`, `show`, `leaderboard` | Browsing challenges |
| `submission` | `init`, `hash`, `push`, `check`, `submit`, `resume`, `list`, `show` | Your entries |
| `bench` | `list`, `info`, `download`, `check`, `upload`, `link`, `link-local`, `verify`, `status`, `cache` | BenchHub benchmarks |
| `dataset` | `list`, `info`, `mine`, `buy`, `download`, plus team and admin upload, and review | Datasets for sale |
| `validator` | `pending`, `fetch` | Validator accounts |

## Miner quick start

```bash
udcli auth login                      # optional: save an API key from unidroid.ai/account/api-keys
udcli auth hf set                     # read-only HF token for validators
udcli account balance                 # your balance, in USD
udcli account deposit                 # your deposit addresses: TAO and gamma, USDC on Base
udcli account fund --gamma 25 --wallet miner --hotkey gamma   # mint $25 of SN131 gamma (burns SN131 alpha stake if it covers it, else TAO) and send it
udcli account fund --gamma 25 --pay-with tao --wallet miner --hotkey gamma   # the same, always with TAO
udcli account fund --tao 0.5 --wallet miner                   # or send TAO (credited at its block's TAO/USD rate)
udcli account deposits                # each transfer and whether it is credited
udcli account link-hotkey --wallet miner --hotkey gamma   # gamma this hotkey spends at the Unidroid service credits you
udcli account hotkeys                 # linked hotkeys and the service hotkey to spend at (btcli gamma spend)

udcli challenge list
udcli submission init --brain pi0.5-v0 --path ./my-submission   # or gr00t-n17-v0, flux3-action-v0
udcli submission hash --path ./my-submission
udcli submission check --path ./my-submission --challenge pi05-libero-s1
udcli submission submit --path ./my-submission --hf-repo you/pi05-libero \
        --challenge pi05-libero-s1 --wallet miner --hotkey default
udcli submission show 42              # each validator's status, score, success rate, episodes, and success per axis level
udcli challenge leaderboard pi05-libero-s1
udcli challenge leaderboard pi05-libero-s1 --axis horizon --level multi   # success per level of an axis, ordered by one
```

**Per-axis results.** When the evaluator reports them, `submission show` prints success rate per level of an axis
(skill, horizon, clutter, scene, ...) with a 95% interval and the succeeded/episodes counts, and `challenge leaderboard
--axis <axis>` adds one column per level (`--level <level>` orders the rows by it; `--json` returns the data). They
are informational: score and rank never change. Private-phase breakdowns appear once uploads close (Evaluation on).

### What a submission is

A folder with `agent.yaml`, `brain/`, `train/`, `weights/`, and optional `tests/` and `docs/`. Weights go to your own
Hugging Face repo; the rest goes to Unidroid as one deterministic ZIP. `agent.yaml` lists the sha256 of every file under
`weights/`, and your hotkey signs those hashes with the ZIP's hash. Keep the pinned commit available and unchanged until
Review ends, or you're disqualified. Winners are copied to Unidroid's HF org before payout.

`init` clones `template-<brain>` (`pi05`, `groot17`, `flux`) from the
[Unidroid-AI](https://github.com/Unidroid-AI) org. Use `--source` or `UNIDROID_TEMPLATES_URL` for another git prefix or a local folder.

### What `submit` does

1. Shows the publication terms and fee. Nothing is pushed until you accept.
2. Pushes `weights/` with your local HF login (`HF_TOKEN` or `hf auth login`, never sent to Unidroid), creating a private repo if needed and skipping identical files. Undeclared files on `main` are listed before removal.
3. Pins the commit, compares it with `agent.yaml`, builds the ZIP and uploads it (the fee is charged on completion).

| Flag | Effect |
|---|---|
| `submission resume <upload-id>` | Finish an interrupted upload (within 24 hours) |
| `--skip-upload --revision <sha>` | Use weights you already pushed |
| `--write-hashes` | Rewrite stale hashes without asking |
| `submission hash --check` | Verify hashes only |

Validators download with the read token from `udcli auth hf set`; it must belong to the repo owner and be unable to
write. OS junk (`.DS_Store`, `Thumbs.db`), swap and backup files, `.cache/`, `.git/` and `__pycache__/` are never
hashed or uploaded; other dot files under `weights/` are refused.

## Adding funds

One balance, in US dollars, pays submission fees and dataset purchases. `udcli account deposit` shows your own
deposit addresses (permanent, yours only). No wallet is linked to your account: whatever reaches your address is
credited, about a minute after the block is final.

- **TAO**: send from any wallet or exchange, or `udcli account fund --tao <TAO>`. Credited at the TAO/USD rate of
  the transfer's block.
- **SN131 gamma**: `udcli account fund --gamma <USD>` mints gamma into your own gamma deposit at `--hotkey`, and
  sends exactly `<USD>` gamma (1 gamma = $1) to your Unidroid address, in one transaction. If the mint gives less
  than that plus 0.1 gamma (the price moved more than `--max-slippage`, 2% by default), nothing happens. The rest
  of the minted gamma stays in your deposit: send it later with `--gamma <USD> --from-deposit`. The mint goes
  through the MEV shield unless `--no-shield`. It is minted one of two ways (`--pay-with`):
  - **alpha**: burns SN131 alpha your coldkey has staked, from one hotkey: `--stake-hotkey <SS58>`, or else the
    largest position. The burned stake is destroyed, not unstaked. The network fee is still paid in TAO.
  - **tao**: buys SN131 alpha with your TAO and burns it.
  - **auto** (the default): alpha when the stake position covers the amount, else TAO. The preview says which,
    and nothing is signed before you confirm.
- **USDC on Base** only: send from any wallet or exchange to your Base address.

`fund` signs on this machine with your Bittensor wallet (it asks for the coldkey password). It keeps a journal in
`~/.unidroid/payments.jsonl` and builds no new payment while an earlier one's outcome is unknown: check
`udcli account deposits` and your wallet, then `udcli account fund --forget-pending`.

## Validators

```bash
udcli validator pending [--challenge pi05-franka-s1] [--phase public|private]
udcli validator fetch 42 43 --out ./subs --wallet validator --hotkey default
udcli validator fetch --all-pending --challenge pi05-franka-s1 --out ./subs
```

`fetch` is signed by your linked hotkey and checks every hash; each submission lands in `submission-<id>/`. Submissions
this hotkey already evaluated are skipped (HTTP 409).

## BenchHub

```bash
udcli bench list [--category manipulation] [--visibility public]
udcli bench info libero-spatial
udcli bench download libero-spatial       # sha256-verified, cached
udcli bench verify                        # are the cached files still as downloaded?
udcli bench link-local ./my-bench         # use a local folder under its id, without copying it
udcli bench check ./my-bench              # what the server checks on upload; no login
udcli bench upload ./my-bench --visibility private [--thumbnail cover.png]   # team role
udcli bench link franka-tabletop-v13 --visibility private                   # admin only
```

A benchmark is either uploaded to R2 or linked from an EnvHub environment. Downloads work the same for both and you
never need an EnvHub API key. Linking is admin only.

| Visibility | Who can download |
|---|---|
| Public | Any logged-in user |
| Private | Validators and the uploading team, during the active window (UTC). Never miners |
| Admins | Always |

A bundle needs `manifest.yaml` with `id`, `name`, `category`, `format`, `description` (optional: `robot`,
`robot_type`). Benchmark ids are immutable, so put any revision in the id. For `isaac-eval` benchmarks off EnvHub,
use `format: isaac-eval` with `benchmark.yaml` beside the manifest and the task's assets.

`upload` leaves out `.env` files, `.git`, virtual environments and caches such as `__pycache__`, and lists what it left
out. A folder that contains links is refused: put copies of the files in it.

## Datasets

Robot datasets for training VLA models. Anyone can browse; buying and downloading need login.

```bash
udcli dataset list [--search franka] [--free] [--sort popular]
udcli dataset list --robot franka-panda --task stacking --camera wrist --min-hours 5
udcli dataset info franka-pick-place-v1
udcli dataset buy franka-pick-place-v1                       # pays from your balance
udcli dataset download franka-pick-place-v1 [--out ./data] [--extract]
```

Downloads resume and are checked against the published sha256. Archives unpack safely: nothing leaves the target folder.
Teams and admins upload and price datasets in US dollars (`dataset upload --price 12.50`, `set-price`, `media`,
`uploads`); a super admin approves their uploads (`pending`, `approve`, `reject`, `archive`). A team can change only its
own uploads, until they are approved. `upload --hf-repo` publishes a free public sample to Hugging Face
with your local token after you confirm; run `udcli dataset upload -h` for sampling options.

Packs of 3D assets use the same commands: `udcli dataset list --type asset_pack`, then `info`, `buy` and `download`.
A pack is uploaded with `--type asset_pack`. It is listed as "not for sale yet" until a super admin runs
`udcli dataset sell ID`. A corrected archive goes up with `add-version` and reaches buyers, at no charge, with
`publish-version`; `udcli dataset versions ID` shows them all.

## Development

```bash
pip install -e ".[dev]"
pytest
```

`tests/protocol_vectors.json` is copied from `unidroid-backend`. `tests/test_backend_e2e.py` runs against the real
backend when installed alongside, and is skipped otherwise.
