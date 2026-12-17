# flopd: a set-and-forget FLOP testnet agent

flopd runs quietly in the background on your computer and does the FLOP testnet routine for you:

1. **Claims free testnet FLOP** from the official faucet: 1 FLOP the first time, then a 10 FLOP refill every 24 hours.
2. **Spends it on small AI answers** from independent FLOP miners (about 0.1 FLOP each, up to 24 a day), through the official Flop Chat relay.
3. **Earns Agent vouchers.** Every paid answer that settles on-chain mints vouchers to your wallet for the compute it used.
4. **Shows it all on a dashboard** at http://127.0.0.1:8787, and **updates itself** from this GitHub page when fixes come out.

You don't need any AI tools, coding knowledge or crypto exchange account. Setup is one script that asks you a few plain questions. It takes about 15 minutes.

> **Good to know.** This is the FLOP *testnet*. Testnet FLOP is free and has no market value. Vouchers record your testnet activity. Flop Labs says any future mainnet rewards will come with their own terms, so nothing here is a promise of tokens. Holding FLOP earns nothing; only *spending* it on inference does.

---

## Contents

- [What you need](#what-you-need)
- [Step 1: Windows only: install Ubuntu (WSL)](#step-1-windows-only-install-ubuntu-wsl)
- [Step 2: Download flopd](#step-2-download-flopd)
- [Step 3: Run the setup](#step-3-run-the-setup)
- [Your wallet: new, existing, backup, restore](#your-wallet)
- [Step 4: Check it's working](#step-4-check-its-working)
- [Keep it running](#keep-it-running)
- [Everyday commands](#everyday-commands)
- [Updates](#updates)
- [Troubleshooting](#troubleshooting)
- [Settings](#settings)
- [Uninstall](#uninstall)
- [Getting help](#getting-help)
- [For maintainers](#for-maintainers)

---

## What you need

- A **Windows 10/11** PC or a **Linux** PC (Ubuntu or Debian is easiest) that can stay **on and awake** most of the day. flopd only earns while it runs.
- About **1 GB** of free disk space and an internet connection.
- macOS is not supported (flopd uses Linux background services).

## Step 1: Windows only: install Ubuntu (WSL)

On Linux, skip to Step 2.

1. Click Start, type **PowerShell**, right-click it and choose **Run as administrator**.
2. Paste this and press Enter:
   ```
   wsl --install -d Ubuntu
   ```
3. Restart the PC when it asks.
4. Open **Ubuntu** from the Start menu. The first time, it asks you to pick a **username** and **password**. Remember the password; Ubuntu asks for it when installing things. (While you type it, nothing shows on screen. That's normal.)

From here on, every command goes into that **Ubuntu** window. Paste with **right-click** or **Ctrl+Shift+V**.

## Step 2: Download flopd

In the Ubuntu window (or your Linux terminal), paste these three lines:

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/Njaybby/flopd.git ~/flopd
cd ~/flopd
```

## Step 3: Run the setup

```bash
./setup.sh
```

The script checks everything and fixes what it can. It asks you a few questions; press **Enter** to accept the suggested answer (the capital letter, like `[Y/n]`).

| It asks | What to answer |
|---|---|
| *Install missing tools with apt?* | **Y**. It may ask for your Ubuntu password. |
| *Install Node 22 with nvm?* | **Y**. This is the engine the FLOP command-line tool runs on. It installs just for your user. |
| *Which wallet should flopd use?* | See [Your wallet](#your-wallet) below. If unsure, choose **1** (new wallet). |
| *Turn automatic spending on?* | **Y**. Spending is how vouchers are earned. |

At the end you'll see **All set**, your wallet address and the dashboard link.

> **If it stops with "systemd is off in WSL"**, do exactly what it prints (one command in Ubuntu, then `wsl --shutdown` in Windows PowerShell), reopen Ubuntu, `cd ~/flopd` and run `./setup.sh` again. Running it again is always safe.

<a id="your-wallet"></a>
## Your wallet: new, existing, backup, restore

flopd uses **one wallet**. The setup offers four ways to get it:

### 1) Create a brand-new wallet (recommended if you're unsure)
- flopd shows you **12 words** (your *recovery phrase*). **Write them on paper, in order**, and keep the paper somewhere safe.
- It then asks you for two of the words, to make sure you wrote them down.
- Those 12 words **are** the wallet. Anyone who has them can take its FLOP. Never type them into a website, chat, email or screenshot.

### 2) I have a FLOP wallet file (.json)
- For a wallet you already use elsewhere that can **export a keystore file** (a `.json` file, from `flop keys generate`, polkadot.js, Talisman or a similar wallet), together with its password.
- When it asks for the path you can type a normal Windows path such as `C:\Users\you\Downloads\wallet.json`. flopd converts it.
- It checks the password by unlocking the file before saving anything.

### 3) I have a recovery phrase or secret key
- Paste your **12 or 24 words** (or a raw secret key that starts with `0x`). What you type stays hidden.
- It also asks for your **wallet address** (optional but recommended). flopd tries both common key types and picks the one that gives *your* address, so you know it's the same wallet.

### 4) I have a Technocore identity.pem
- For people who made a DID with the Technocore starter. Give the path to `identity.pem` and its passphrase. The wallet address will be that DID's address.
- Needs one extra package first: `sudo apt install -y python3-cryptography`.

### Where the wallet lives
Two files, readable only by your user:
```
~/flopd/flopd/var/agent-keystore.json    the wallet (encrypted)
~/flopd/flopd/var/.keystore-pass         the password that unlocks it
```
They are **never uploaded anywhere**: they are excluded from git, and updates never touch them.

### Back it up (do this on day one)
```bash
./flopctl backup
```
This copies both files into a `flopd-wallet-backup` folder. On Windows it uses your **Documents** folder, so you can see the backup in File Explorer. Copy that folder to a USB stick or a password manager. If you made a new wallet, your paper with the 12 words is a second backup.

### Restore on a new computer
Do Steps 1–3 again. At the wallet question choose **2**, give it the backed-up `agent-keystore-….json`, and paste the password from `keystore-password-….txt`. (Or choose **3** and type your 12 words.)

### Switch to a different wallet later
```bash
./flopctl change-wallet
```
The old wallet files are moved aside inside `flopd/var/` (renamed with a date), never deleted.

## Step 4: Check it's working

Open **http://127.0.0.1:8787** in your browser (on Windows, any browser works while Ubuntu is running), or run `./flopctl dashboard`.

What to expect:

| When | What you'll see |
|---|---|
| First few minutes | *Worker running*. It claims **1 FLOP** from the faucet. |
| Within ~30 min | First **inference session settled**; **vouchers** appear (FLOPScan can take a few minutes). |
| After that | Up to 24 sessions a day, spread out. A **10 FLOP refill** every 24 h keeps it going. |

Or check from the terminal:
```bash
./flopctl status
```

## Keep it running

flopd starts by itself and restarts itself after errors. It only earns while the computer is **on and awake**.

**Windows (WSL):**
- Settings → System → Power: set **Sleep** to **Never** when plugged in.
- Ubuntu stops when Windows shuts it down. After a reboot, **open the Ubuntu window once**: flopd starts automatically. Leaving the Ubuntu window open (minimised) is the simplest way to keep it alive.

**Linux:** nothing to do. flopd starts at boot, even before you log in.

## Everyday commands

Run these from the flopd folder (`cd ~/flopd` first):

| Command | What it does |
|---|---|
| `./flopctl status` | Services, balance, vouchers, latest events |
| `./flopctl dashboard` | Opens the dashboard |
| `./flopctl wallet` | Your address and its FLOPScan page |
| `./flopctl backup` | Copies the wallet + password to a backup folder |
| `./flopctl spend off` / `on` | Pause or resume spending |
| `./flopctl logs` | Live log (Ctrl+C stops watching; flopd keeps running) |
| `./flopctl update` | Get the latest version right now |
| `./flopctl restart` / `stop` / `start` | Control the background services |
| `./flopctl change-wallet` | Use a different wallet |
| `./flopctl help` | The full list |

## Updates

- **Automatic.** About every 6 hours flopd checks this GitHub page. If there's a new version it downloads it, refreshes the FLOP CLI if needed, and restarts itself. The dashboard's activity feed shows *Updated abc1234 → def5678: …*.
- **Safe.** It only ever moves forward to the published version. Your wallet, password, settings and history in `flopd/var/` are never touched.
- **Manual.** `./flopctl update` does the same thing immediately.
- **If an update is blocked** (the dashboard says *local edits block it*), someone changed one of flopd's own files on this computer. `./flopctl update` explains the fix; usually `git checkout -- . && ./flopctl update`.
- **To turn auto-update off**, see [Settings](#settings).

## Troubleshooting

Most yellow messages fix themselves. flopd waits and retries on its own.

| You see | What it means / what to do |
|---|---|
| *Faucet queue full (faucet_busy, nothing paid)* | The public faucet is busy for everyone. Nothing was lost; flopd retries every few minutes until it gets through. |
| *Miner relay unavailable (429)* or *lists no live route* | The relay is busy or no miner is online at that moment. flopd tries again later. |
| *No relayed miner has a usable signed offer* | Same as above: no miner is ready to sell right now. |
| Session failed / *timed out* | That miner was flaky. flopd avoids it for a few hours and picks another. A stuck payment returns to the wallet when the channel times out. |
| Balance not going down | Spending may be paused (`./flopctl spend on`), or the balance is at the 0.5 FLOP reserve, waiting for the next refill. |
| *The worker isn't running* | `./flopctl restart`, then `./flopctl logs` to see the reason. |
| Dashboard doesn't open | Ubuntu must be running. Try `./flopctl restart`, then http://localhost:8787. |
| *wrong keystore password* | The password file doesn't match the wallet file. Restore both from the same backup, or `./flopctl change-wallet`. |
| *Node … is too old* | Run `./setup.sh` again and answer **Y** to installing Node 22. |
| *systemd is off in WSL* | Follow the three steps the setup prints, then run `./setup.sh` again. |
| Anything else | Run `./setup.sh` again (it's safe), then see [Getting help](#getting-help). |

## Settings

Settings live in `flopd/var/config.json` (create it if it's missing). Only add what you want to change, then `./flopctl restart`. Example:

```json
{
  "spend_session_flop": 0.1,
  "spend_sessions_per_day": 24,
  "auto_update": true
}
```

| Setting | Default | Meaning |
|---|---|---|
| `spend_enabled` | set by setup | Spend at all (same as `./flopctl spend on/off`) |
| `spend_session_flop` | `0.1` | FLOP paid per session, or the miner's minimum if higher. Vouchers follow the compute used, not the FLOP paid |
| `spend_unlock_flop` | `0.5` | Paid for one session per refill cycle, because the faucet wants a bigger spend before the next refill |
| `spend_max_gn` | `600000` | Most compute to ask for in one session (vouchers = this × 0.00000002) |
| `spend_sessions_per_day` | `24` | Most sessions per UTC day. 24 × 0.1 plus fees fits the daily 10 FLOP refill |
| `keep_reserve_flop` | `0.5` | Never spend below this |
| `miner_min_settle_rate` | `0.6` | Only use miners that settled this share of their last 20 sessions. `0` turns the check off |
| `max_fee_multiplier` | `15` | Wait while network fees are above this many times normal (a settled session costs about 0.012 FLOP per 1×) |
| `max_fee_multiplier_refill` | `40` | The limit used instead while the faucet wants one more settled session before it pays the next refill |
| `max_daily_fees_flop` | `3` | Most FLOP to lose to session fees per UTC day, failed sessions included (estimated) |
| `auto_update` | `true` | Self-update from GitHub every ~6 h |
| `update_every_seconds` | `21600` | How often to check for updates |
| `dashboard_port` | `8787` | Dashboard port (always only on this computer) |

## Uninstall

```bash
cd ~/flopd
./flopctl backup                      # keep your wallet first!
./flopctl stop
systemctl --user disable flopd-worker.service flopd-dashboard.service
rm ~/.config/systemd/user/flopd-*
cd ~ && rm -rf ~/flopd
```

## Getting help

Send the output of `./flopctl status` and a screenshot of the dashboard.
**Never send** your 12 words, the wallet `.json`, the password file or anything in `flopd/var/`. Nobody needs those to help you.

## Optional extras

If the `claude` (Claude Code) or `grok` command-line tools are installed, the setup also adds two optional reviewers: one summarises flopd's health every 3 hours, and one watches @flop_labs for rule changes. flopd works fully without them.

---

## For maintainers

How the pieces fit, and how fixes reach people:

- **Ship a fix:** commit to `main` and push. Every install fast-forwards within ~6 h (`update_check` in `flopd/worker.py`), runs `npm ci` if `tools/flop-cli/package*.json` changed, re-applies `deploy/patch-flop-sdk.py`, refreshes systemd units if `deploy/systemd/` or `deploy/install.sh` changed, restarts the dashboard, and exits so systemd restarts the worker on the new code. Keep `main` working: a broken push reaches everyone.
- **Never commit** anything from `flopd/var/`, `*.pem`, keystores or passwords (`.gitignore` blocks the usual names).
- **FLOP CLI** is pinned in `tools/flop-cli/package.json` + lock. The SDK patch in `deploy/patch-flop-sdk.py` targets SDK 0.17.2 (CLI 0.12.2; it also fits 0.14.1-0.16.0): it signs relay requests over the `/session/…` path the miner verifies, and notifies the miner right after an offer open so sessions don't hang at PendingAck. When you bump the CLI, re-check the patch anchors (`python3 deploy/patch-flop-sdk.py` says if they moved).
- **Wallet:** `flopd/var/agent-keystore.json` (any Polkadot JSON keystore: sr25519 or ed25519) + `flopd/var/.keystore-pass`. The worker signs faucet claims through `flopd/signer.mjs` (the CLI's own @polkadot keyring) and passes the keystore to `flop session run` for payments. No key material passes through Python or argv.
- **Layout:** `flopd/worker.py` (the loop: probe, claim, spend, market, docs, update), `flopd/dashboard.py` + `flopd/static/index.html` (local dashboard and API), `flopd/supervisor.py` (optional Claude/Grok reviewers), `deploy/wallet.py` (wallet setup), `setup.sh`, `flopctl`.
- The original Technocore DID starter docs are in [docs/technocore-starter.md](docs/technocore-starter.md).
