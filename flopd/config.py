"""Settings for flopd. Defaults live here; overrides live in var/config.json.

Nothing in this file is secret. The wallet is flopd/var/agent-keystore.json, unlocked only by
the worker process (password in flopd/var/.keystore-pass), never by an LLM supervisor.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # the repo root
PKG = Path(__file__).resolve().parent
VAR = PKG / "var"
DB_PATH = VAR / "flopd.sqlite3"
CONFIG_PATH = VAR / "config.json"
REPORTS = VAR / "reports"
SANDBOX = VAR / "sandbox"  # cwd for LLM runs: no keys in here

NETWORKS = {
    "devnet": {
        "rpc": "https://rpc.devnet.flop.network/",
        "genesis": "0x99c172c095340ace980631f9123544c6bebd4839f3437e463533422d8be2d631",
        "counts": False,
        "indexer": "https://explorer.devnet.flop.network",
    },
    "testnet": {
        "rpc": "https://testnet.flop.network/",
        "genesis": "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800",
        "counts": True,  # only once scoring is activated
        "opening_spec_version": 1014035,
        "indexer": "https://mailbox.testnet.flop.network",  # official signed-offer feed
    },
}

KEYSTORE = VAR / "agent-keystore.json"    # the wallet: made by ./setup.sh (deploy/wallet.py)
KEYSTORE_PASS = VAR / ".keystore-pass"    # 0600; only the worker reads it
FLOP_BIN = ROOT / "tools/flop-cli/node_modules/.bin/flop"

FAUCET = "https://faucet.flop.network"
EXPLORER_API = "https://testnet.flopscan.io/api"
GATEWAY_HEALTH = "https://api.flop.network/health"
MCP_HEALTH = "https://mcp.flop.network/health"
FAQ_URL = "https://ask.flop.finance/docs/network-testnet"
TESTNET_PAGE = "https://flop.finance/testnet/"
AIRDROP_PAGE = "https://flop.finance/airdrop/"

DEFAULTS: dict = {
    # Which network the worker claims and spends on.
    #   "auto": devnet rehearsal until a testnet faucet is verified, then testnet.
    #   "devnet" / "testnet": pin it.
    "mode": "auto",
    "loop_seconds": 60,  # how often the loop wakes; each task keeps its own schedule
    "probe_every_seconds": 600,
    "docs_every_seconds": 1800,
    "claim_every_seconds": 86400,
    "claim_jitter_seconds": 1800,
    # Paid inference (what actually earns: Agent vouchers mint when a session settles,
    # from testnet block 448,897). Remote wallets reach miners through the official
    # Flop Chat relay (chat.flop.network/api/miner-session/<miner>), the same route the
    # chat app uses for wallet payments. spend_miner "relay" picks a live relayed miner
    # each session; set an ss58 + spend_endpoint to pin one instead.
    # Placeholders: {flop} {network} {keystore} {miner} {endpoint} {model} {amount} {prompt} {indexer}.
    "spend_enabled": False,
    "spend_miner": "relay",
    "spend_endpoint": "",
    "spend_relay": "https://chat.flop.network",
    "spend_model": "",  # empty: any model the relay offers
    "spend_command": ["{flop}", "--network", "{network}", "--rpc-timeout", "120000",
                      "--keystore", "{keystore}", "--password-env", "FLOP_KEY_PASSWORD",
                      "session", "run", "--miner", "{miner}", "--endpoint", "{endpoint}",
                      "--model", "{model}", "--indexer", "{indexer}", "--prompt", "{prompt}",
                      "--max-flop", "{amount}", "--max-duration", "1200", "--max-tokens", "256",
                      "--via", "offer", "--json"],
    "spend_timeout_seconds": 1500,
    # Skip sessions while chain fees are congested: above this multiple of the normal fee, one
    # session can cost more in fees than it pays the miner. 1.0 = normal.
    "max_fee_multiplier": 3,
    "market_every_seconds": 1800,
    # Refund our own expired, unsettled sessions (their escrow stays locked until we ask for it).
    "reclaim_every_seconds": 10800,
    "indexer_testnet": None,
    # Cooperative close pays the whole escrow, and the voucher follows what was paid.
    # The faucet refills 10 FLOP/24 h once >= 0.5 FLOP has been spent, so ~9 x 0.9
    # (plus ~0.06 fees each) uses the daily refill without dipping into the reserve.
    "spend_amount_flop": "0.9",
    "spend_sessions_per_day": 9,
    "keep_reserve_flop": 0.5,
    # Supervisors
    "haiku_every_seconds": 10800,
    "xwatch_every_seconds": 10800,
    "llm_timeout_seconds": 420,
    "dashboard_port": 8787,
    # Self-update: every ~6 h the worker fast-forwards this checkout to the published code
    # (git pull --ff-only), refreshes the FLOP CLI if it changed, and restarts. Set false to stop.
    "auto_update": True,
    "update_every_seconds": 21600,
    # The Node (>= 22) setup.sh found; empty means "node" on PATH.
    "node_bin": "",
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            pass
    return cfg


def save(cfg: dict) -> None:
    VAR.mkdir(parents=True, exist_ok=True)
    overrides = {k: v for k, v in cfg.items() if DEFAULTS.get(k) != v}
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(overrides, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_PATH)
