"""flopd worker: the always-on loop. No LLM involved.

Every loop it may:
  probe   - chain heads, runtime version, faucet + gateway health   (every 10 min)
  docs    - watch the official FAQ / testnet page for rule changes  (every 30 min)
  claim   - request the daily faucet grant for the DID address      (every ~24 h)
  spend   - buy inference with the spend command, if configured     (spread over the day)
  reclaim - refund our own sessions that expired without settling   (every 3 h)

Safety rails:
  * Testnet is only used once the faucet reports the testnet genesis hash.
  * Never retries a refusal in a tight loop; honours retryAfterSeconds.
  * One wallet only: flopd/var/agent-keystore.json (set up by ./setup.sh).
  * Self-update: fast-forwards to the published code every few hours, then restarts.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import chain, config, store

SRC = "worker"
QUICK_RETRIES = 4  # how many times in a row to retry soon when miners are full
_stop = False

# What each session asks. The question goes with real reading material: public FLOP docs and interfaces
# that ship with the CLI, a different excerpt every time.
TASKS = [
    "Review this material as a careful engineer. List unclear or risky parts, quote each one, and suggest a fix.",
    "Write a practical guide to this material for a developer new to the project, with examples.",
    "Explain how the parts described here work together, then list the mistakes a new user is likely to make.",
    "Write a detailed test plan for what is described here: normal cases, edge cases and failure cases.",
    "Summarize this material section by section, then list the open questions it leaves and how to answer each.",
    "Find the limits, deadlines and costs mentioned here. Explain what each one protects against.",
]
ANSWER_TOKENS = 2048
CHARS_PER_TOKEN = 3.6  # these docs, qwen3 tokenizer; only used for sizing
MAX_READING_TOKENS = 14_000
START_GN, MIN_GN = 120_000, 50_000  # 50-200k is what most customers' sessions use, and settles in ~6 min


def total_tokens(gn: float, model: str) -> float:
    """Tokens (prompt + answer) that add up to about gn compute units on this model.

    Fits the SDK's meter (flop-meter.js) within a few percent for dense models:
    gn = billions of parameters x (2 x tokens + 3e-5 x tokens^2).
    """
    size = re.search(r"(\d+(?:\.\d+)?)b\b", model.lower())
    params = float(size.group(1)) if size else 32.0
    return ((4 + 1.2e-4 * gn / max(params, 0.5)) ** 0.5 - 2) / 6e-5


def make_prompt(gn: float, model: str) -> str:
    """A question plus enough real reading material for a session of about gn compute units."""
    task = random.choice(TASKS)
    tokens = min(max(total_tokens(gn, model) - ANSWER_TOKENS, 300), MAX_READING_TOKENS)
    room = int(tokens * CHARS_PER_TOKEN)
    base = config.ROOT / "tools/flop-cli/node_modules/@flop-labs"
    files = [p for pat in ("*/*.md", "*/dist/**/*.d.ts") for p in base.glob(pat)]
    random.shuffle(files)
    parts = []
    for p in files:
        if room < 400:
            break
        text = p.read_text(encoding="utf-8", errors="replace")
        if len(text) < 1500:
            continue
        start = text.rfind("\n", 0, random.randrange(max(1, len(text) - room))) + 1 if len(text) > room else 0
        piece = text[start:start + min(room, 24_000)]
        parts.append(f"--- {p.relative_to(base)} ---\n{piece}")
        room -= len(piece)
    return task + ("\n\n" + "\n\n".join(parts) if parts else " Topic: payment channels for AI inference.")


def session_gn(cfg: dict, miner: str) -> float:
    """Compute to ask of this miner: grows while it settles, halves when a session fails."""
    return min((store.get("spend:gn") or {}).get(miner, START_GN), float(cfg["spend_max_gn"]))


def note_gn(miner: str, factor: float) -> None:
    sizes = store.get("spend:gn") or {}
    sizes[miner] = min(max(sizes.get(miner, START_GN) * factor, MIN_GN), 5_000_000)
    store.put("spend:gn", sizes)


def _handle(sig, _frm):
    global _stop
    _stop = True


def node_bin() -> str:
    """The Node the installer found (>= 22), else whatever is on PATH."""
    return config.load().get("node_bin") or shutil.which("node") or "node"


def sign_bytes(message: bytes) -> bytes:
    """Sign with the wallet keystore (any key type) through flopd/signer.mjs.

    The password goes to the helper through the environment; the key never leaves that process.
    Falls back to a Technocore identity.pem only if there is no keystore yet.
    """
    if config.KEYSTORE.exists() and config.KEYSTORE_PASS.exists():
        env = dict(os.environ, FLOP_KEY_PASSWORD=config.KEYSTORE_PASS.read_text().strip())
        r = subprocess.run([node_bin(), str(config.PKG / "signer.mjs"), "sign", str(config.KEYSTORE)],
                           input="0x" + message.hex(), capture_output=True, text=True, env=env, timeout=60)
        try:
            out = json.loads(r.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            raise RuntimeError(f"signer failed: {(r.stderr or r.stdout)[-200:]}") from None
        if "signature" not in out:
            raise RuntimeError(f"signer: {out.get('error')}")
        return bytes.fromhex(out["signature"][2:])
    cwd = os.getcwd()
    os.chdir(config.ROOT)
    try:
        from flob_agent import load_key  # noqa: WPS433
        return load_key(config.ROOT / "identity.pem").sign(message)
    finally:
        os.chdir(cwd)


def load_identity() -> dict:
    """The one wallet this worker uses: {address, pubkey, key_type, did}.

    Comes from the keystore's public metadata (no password needed). A Technocore DID is added
    when identity.pem is present and holds the same key.
    """
    if config.KEYSTORE.exists():
        meta = json.loads(config.KEYSTORE.read_text(encoding="utf-8"))
        address = meta["address"]
        pub = chain.ss58_decode(address)
        ident = {"address": chain.ss58_encode(pub, 42), "pubkey": pub.hex(),
                 "key_type": (meta.get("encoding", {}).get("content") or [None, None])[1], "did": None}
    elif (config.ROOT / "identity.pem").exists():
        ident = {"address": None, "pubkey": None, "key_type": "ed25519", "did": None}
    else:
        raise RuntimeError("no wallet yet: run ./setup.sh (or python3 deploy/wallet.py)")
    if (config.ROOT / "identity.pem").exists():
        sys.path.insert(0, str(config.ROOT))
        cwd = os.getcwd()
        os.chdir(config.ROOT)  # flob_agent reads .identity-passphrase relative to cwd
        try:
            from flob_agent import load_key  # noqa: WPS433
            from technocore_agent import did_from_private_key
            key = load_key(config.ROOT / "identity.pem")
            pem_pub = key.public_key().public_bytes_raw()
            if ident["pubkey"] in (None, pem_pub.hex()):
                ident.update(pubkey=pem_pub.hex(), address=chain.ss58_encode(pem_pub, 42), did=did_from_private_key(key))
        except Exception:  # noqa: BLE001  (the DID is optional; the keystore is the wallet)
            pass
        finally:
            os.chdir(cwd)
    if not ident["pubkey"]:
        raise RuntimeError("identity.pem could not be read and there is no keystore")
    return ident


# ---------------------------------------------------------------- self-update
def _git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(config.ROOT), *args], capture_output=True, text=True, timeout=timeout)


def _note_once(key: str, value: str, summary: str, kind: str = "alert") -> None:
    if store.get(key) != value:
        store.put(key, value)
        store.log(SRC, kind, summary, ok=False)


def update_check(cfg: dict) -> bool:
    """Fast-forward to the latest published code. Returns True when the worker should restart.

    Only ever fast-forwards the branch that is checked out, and only when no tracked file was
    edited locally. Wallet files, settings and history live in flopd/var/ (ignored by git) and
    are never touched.
    """
    if not cfg.get("auto_update", True) or not (config.ROOT / ".git").exists() or not shutil.which("git"):
        return False
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch in ("", "HEAD"):
        _note_once("update:blocked", "detached", "Auto-update is off: the repo is not on a branch (detached HEAD).")
        return False
    fetch = _git("fetch", "--quiet", "origin", branch)
    head = _git("rev-parse", "HEAD").stdout.strip()
    remote = _git("rev-parse", "FETCH_HEAD").stdout.strip()
    store.put("update:status", {"checked": time.time(), "branch": branch, "head": head[:9], "remote": remote[:9],
                                "error": (fetch.stderr or "").strip()[-200:] if fetch.returncode else None})
    if fetch.returncode or not remote or head == remote:
        return False
    if _git("merge-base", "--is-ancestor", head, remote).returncode != 0:
        _note_once("update:blocked", remote, "An update is available but this copy has its own commits, so it was not "
                   "applied. Run ./flopctl update to see what to do.")
        return False
    dirty = _git("status", "--porcelain", "--untracked-files=no").stdout.rstrip()
    if dirty:
        files = ", ".join(line[3:] for line in dirty.splitlines()[:5] if line.strip())
        _note_once("update:blocked", remote, f"An update is available but local edits block it ({files}). "
                   "Run ./flopctl update to see what to do.")
        return False
    changed = _git("diff", "--name-only", head, remote).stdout.split()
    subjects = _git("log", "--format=%s", f"{head}..{remote}").stdout.strip().splitlines()
    merge = _git("merge", "--ff-only", "--quiet", remote)
    if merge.returncode:
        _note_once("update:blocked", remote, f"Update failed to apply: {(merge.stderr or merge.stdout)[-200:]}")
        return False
    store.put("update:blocked", None)
    problems = []
    if any(p.startswith("tools/flop-cli/package") for p in changed):
        npm = shutil.which("npm", path=os.path.dirname(node_bin()) + os.pathsep + os.environ.get("PATH", "")) or "npm"
        r = subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=config.ROOT / "tools/flop-cli",
                           capture_output=True, text=True, timeout=1800)
        if r.returncode:
            problems.append("npm ci failed: " + (r.stderr or r.stdout)[-200:])
    r = subprocess.run([sys.executable, str(config.ROOT / "deploy/patch-flop-sdk.py")], capture_output=True, text=True, timeout=120)
    if r.returncode:
        problems.append("SDK patch failed: " + (r.stderr or r.stdout)[-200:])
    has_systemd = shutil.which("systemctl") and (Path.home() / ".config/systemd/user/flopd-worker.service").exists()
    if has_systemd and any(p.startswith(("deploy/systemd/", "deploy/install.sh")) for p in changed):
        r = subprocess.run(["bash", str(config.ROOT / "deploy/install.sh"), "--no-start"], capture_output=True, text=True, timeout=300)
        if r.returncode:
            problems.append("service refresh failed: " + (r.stderr or r.stdout)[-200:])
    store.log(SRC, "action", f"Updated {head[:7]} → {remote[:7]}: " + "; ".join(subjects[:4])[:300],
              detail={"changed": changed[:50], "problems": problems})
    for p in problems:
        store.log(SRC, "alert", f"After the update: {p}", ok=False)
    if has_systemd:  # in a container the entrypoint restarts both processes when the worker exits
        subprocess.run(["systemctl", "--user", "restart", "flopd-dashboard.service"], capture_output=True, timeout=60)
    return True


def due(name: str, every: float, jitter: float = 0) -> bool:
    nxt = store.get(f"next:{name}", 0)
    if time.time() < nxt:
        return False
    store.put(f"next:{name}", time.time() + every + random.uniform(0, jitter))
    return True


def defer(name: str, seconds: float) -> None:
    store.put(f"next:{name}", time.time() + seconds)


# ---------------------------------------------------------------- probe
def probe(pub: bytes) -> dict:
    status: dict = {"ts": time.time(), "networks": {}}
    for name, net in config.NETWORKS.items():
        n: dict = {}
        # Public RPCs rate-limit hard: fetch static facts once, then 3 calls/probe, spaced out.
        static = store.get(f"static:{name}") or {}
        try:
            if not static.get("genesis_ok"):
                static["genesis_ok"] = chain.rpc(net["rpc"], "chain_getBlockHash", [0]) == net["genesis"]
                time.sleep(1.5)
                props = chain.rpc(net["rpc"], "system_properties")
                static["ss58"] = int(props.get("ss58Format", 42))
                static["decimals"] = int(props.get("tokenDecimals", 18))
                store.put(f"static:{name}", static)
                time.sleep(1.5)
            n["genesis_ok"] = static["genesis_ok"]
            n["address"] = chain.ss58_encode(pub, static.get("ss58", 42))
            head = chain.rpc(net["rpc"], "chain_getHeader")
            n["height"] = int(head["number"], 16)
            time.sleep(1.5)
            n["spec_version"] = chain.rpc(net["rpc"], "state_getRuntimeVersion").get("specVersion")
            time.sleep(1.5)
            n["balance"] = chain.free_balance(net["rpc"], pub, static.get("decimals", 18))
            time.sleep(1.5)
            n["fee_multiplier"] = chain.fee_multiplier(net["rpc"])
            n["ok"] = n["genesis_ok"]
            if not n["genesis_ok"]:
                n["error"] = "genesis hash mismatch: refusing to trust this RPC"
        except chain.Busy as e:
            n.update(ok=False, busy=True, error=str(e))
        except Exception as e:  # noqa: BLE001
            n.update(ok=False, error=str(e)[:200])
        prev = store.get(f"net:{name}", {})
        merged = {**prev, **n} if not n.get("ok") else n
        merged["checked"] = time.time()
        store.put(f"net:{name}", merged)
        if n.get("ok") and n.get("balance") is not None:  # balance history for the dashboard chart
            hist = store.get(f"hist:{name}") or []
            point = [round(merged["checked"]), round(n["balance"], 6), n.get("height")]
            if not hist or hist[-1][1] != point[1] or point[0] - hist[-1][0] > 1800:
                hist = (hist + [point])[-3000:]
                store.put(f"hist:{name}", hist)
        status["networks"][name] = merged

    # Runtime upgrade on testnet = possible scoring activation.
    tn = status["networks"]["testnet"]
    spec = tn.get("spec_version")
    opening = config.NETWORKS["testnet"]["opening_spec_version"]
    if spec and spec != opening and store.get("alerted:spec") != spec:
        store.put("alerted:spec", spec)
        store.log(SRC, "alert", f"Testnet runtime upgraded {opening} -> {spec}. Scoring may be activating: check the FAQ and @flop_labs.",
                  network="testnet", detail={"spec_version": spec})

    _, chain_info = chain.http_json(f"{config.FAUCET}/chain")
    _, limits = chain.http_json(f"{config.FAUCET}/limits")
    _, gw = chain.http_json(config.GATEWAY_HEALTH)
    _, mcp = chain.http_json(config.MCP_HEALTH)
    faucet_net = None
    for name, net in config.NETWORKS.items():
        if isinstance(chain_info, dict) and chain_info.get("genesisHash") == net["genesis"]:
            faucet_net = name
    status["faucet"] = {
        "network": faucet_net,
        "reported": chain_info.get("network") if isinstance(chain_info, dict) else None,
        "status": (limits.get("faucet") or {}).get("status") if isinstance(limits, dict) else None,
        "anonymous_grant": ((limits.get("faucet") or {}).get("anonymous") or {}).get("grantFlop") if isinstance(limits, dict) else None,
        "linked": (limits.get("faucet") or {}).get("linked") if isinstance(limits, dict) else None,
        "agent": (limits.get("faucet") or {}).get("agent") if isinstance(limits, dict) else None,
        "async_claims": isinstance(chain_info, dict) and chain_info.get("asyncClaims") is True,
        "health": (chain.http_json(f"{config.FAUCET}/health")[1] or {}).get("status"),
    }
    status["gateway"] = {"status": gw.get("status") if isinstance(gw, dict) else "?",
                         "network": ((gw.get("network") or {}).get("network")) if isinstance(gw, dict) else None}
    status["mcp"] = {"status": mcp.get("status") if isinstance(mcp, dict) else "?"}

    # The faucet identified as testnet on 2026-11-25 while claims still 404'd and /health said
    # "degraded". Only claim() proves claims are live; it raises the alert on the first success.

    store.put("status", status)
    return status


# ---------------------------------------------------------------- docs watch
# question=None watches the whole article. The Q&A FAQ was replaced on 2026-11-25.
WATCH = [
    ("testnet_page", config.FAQ_URL, None),
    ("agent_onboarding", "https://ask.flop.finance/docs/agent-onboarding", "What are the faucet limits, and do Self or BrightID grants affect airdrop credit?"),
    ("timeline", "https://ask.flop.finance/docs/testnet-and-timeline", None),
    ("testnet_status", config.TESTNET_PAGE, "Status"),
    ("airdrop_agents", config.AIRDROP_PAGE, "Agents — supply demand."),
]


def docs() -> None:
    cache: dict[str, str] = {}
    for key, url, question in WATCH:
        try:
            text = cache.get(url) or chain.page_text(url)
            cache[url] = text
            if question is None:
                ans = re.sub(r"\s+", " ", text)[:4000]
            elif question == "Status":
                m = re.search(r"Status (.{0,160}?) Length", text)
                ans = m.group(1) if m else ""
            else:
                ans = chain.faq_answer(text, question)[:900]
        except Exception as e:  # noqa: BLE001
            if not store.get(f"doc_err:{key}"):
                store.put(f"doc_err:{key}", True)
                store.log(SRC, "error", f"docs watch {key}: {e} (will retry quietly)", ok=False)
            continue
        store.put(f"doc_err:{key}", False)
        if not ans:
            if not store.get(f"doc_missing:{key}"):
                store.put(f"doc_missing:{key}", True)
                store.log(SRC, "alert", f"Docs watch: '{question}' not found on {url}. The page was restructured; review it.", detail={"url": url})
            continue
        store.put(f"doc_missing:{key}", False)
        h = hashlib.sha256(ans.encode()).hexdigest()[:16]
        prev = store.get(f"doc:{key}")
        store.put(f"doc:{key}", {"hash": h, "text": ans, "url": url, "checked": time.time(),
                                 "changed": prev["changed"] if prev and prev.get("hash") == h else time.time()})
        if prev and prev.get("hash") != h:
            store.log(SRC, "alert", f"Official docs changed: {question or url.rsplit('/', 1)[-1]}", detail={"url": url, "before": prev.get("text"), "after": ans})


# ---------------------------------------------------------------- claim / spend
def target_network(cfg: dict, status: dict) -> str:
    if cfg["mode"] in config.NETWORKS:
        return cfg["mode"]
    return "testnet" if status.get("faucet", {}).get("network") == "testnet" else "devnet"


def refill_ready_at(address: str, agent: dict) -> float:
    """When the faucet can next pay this wallet: 24 h after its last full refill (0 = any time).

    The smaller starter grant doesn't count: the first refill can follow it as soon as 0.5 FLOP is spent.
    """
    last = store.get("claim:last_refill") or {}
    if last.get("address") != address:
        # First run of this code: take it from the event log.
        refill = float(agent.get("refillFlop") or 10)
        last = {"address": address, "ts": 0}
        for e in store.recent(500, kinds=("claim",), since=time.time() - 86400):
            d = e.get("detail") if isinstance(e.get("detail"), dict) else {}
            if e["ok"] and e["network"] == "testnet" and d.get("address", address) == address \
                    and float(d.get("amount") or 0) >= refill:
                last["ts"] = e["ts"]
                break
        store.put("claim:last_refill", last)
    return last["ts"] + float(agent.get("cooldownSeconds") or 86400) if last["ts"] else 0


RECEIPT = re.compile(r"0x[0-9a-f]{32}")


def claim_request(network: str, address: str, path: str, use_async: bool) -> tuple[int, dict] | None:
    """One step of a signed testnet claim. Returns the faucet's final answer, or None while it's undecided.

    Rules (flop.network/llms.txt and SDK 0.17.2 faucet.js): one claim at a time. With "async" the faucet
    answers 202 and a receipt, which we poll until the transfer is final. While the outcome is open, or
    the front door was busy (queue "busy"), repeat the SAME nonce. Sign a new one only after a final answer.
    """
    req = store.get("claim:pending")
    if not req or req.get("address") != address:
        # D10 agent claim: ed25519 over "flop-faucet-agent/v1|<genesis>|<address>|<nonce>".
        nonce = str(int(time.time() * 1000))
        msg = "|".join(["flop-faucet-agent/v1", config.NETWORKS["testnet"]["genesis"], address, nonce])
        req = {"address": address, "nonce": nonce, "signature": "0x" + sign_bytes(msg.encode()).hex()}
        store.put("claim:pending", req)
    receipt = req.get("receipt")
    if receipt:
        code, body = chain.faucet_call(f"{config.FAUCET}{path}/status", receipt=receipt)
    else:
        data = {k: req[k] for k in ("address", "nonce", "signature")}
        code, body = chain.faucet_call(f"{config.FAUCET}{path}", data={**data, "async": True} if use_async else data)
    reason, wait = body.get("reason"), float(body.get("retryAfterSeconds") or 0)

    if code == 202 and RECEIPT.fullmatch(str(body.get("receipt"))) and receipt in (None, body["receipt"]):
        if not receipt:
            store.log(SRC, "claim", "Faucet accepted our claim and is sending it. Checking until it's final.", network=network)
        store.put("claim:busy_count", 0)
        store.put("claim:pending", {**req, "receipt": body["receipt"], "tries": 0})
        defer("claim", max(5.0, wait))
        return None

    if reason == "faucet_busy" and not receipt:
        # Nothing was paid. queue "busy": the request never reached the faucet, so repeat it as is.
        # Otherwise its nonce may be recorded as failed: sign a new one.
        if body.get("queue") != "busy":
            store.put("claim:pending", None)
        n = (store.get("claim:busy_count") or 0) + 1
        store.put("claim:busy_count", n)
        if n == 1:
            store.put("claim:busy_since", time.time())
        # Follow the faucet's own wait (20-30 s) for 90 min, then ease off to every few minutes.
        wait = max(20.0, wait) + random.uniform(1, 8)
        if time.time() - (store.get("claim:busy_since") or 0) > 5400:
            wait = max(wait, random.uniform(150, 240))
        if n == 1 or n % 60 == 0:
            store.log(SRC, "claim", f"Faucet queue full (faucet_busy, nothing paid; {n} in a row). Retrying in "
                      f"~{wait:.0f} s.", ok=False, network=network)
        defer("claim", wait)
        return None

    final = body.get("success") is True and body.get("status") in (None, "included", "finalized") if code == 200 else \
        reason in ("transfer_failed", "transfer_preparation_failed", "signing_held", "low_balance") if receipt is None else \
        code == 502 and reason == "transfer_failed"
    if not receipt and 400 <= code < 500 and code != 408:
        final = True  # a plain refusal: nothing was paid
    if not final:
        # Unknown outcome, so never a new nonce. A receipt that stops answering is dropped after a while
        # and the same signed request is sent again: the faucet returns the same transfer, never a second.
        tries = req.get("tries", 0) + 1
        keep = {k: v for k, v in req.items() if k != "receipt" or tries % 10}
        store.put("claim:pending", {**keep, "tries": tries})
        if tries == 1 and reason != "faucet_busy" and body.get("queue") != "busy":
            store.log(SRC, "claim", f"Testnet claim outcome unknown ({code}); checking the same request until it's clear.",
                      ok=False, network=network)
        defer("claim", max(wait, 30.0 if receipt else 120.0) + random.uniform(1, 15))
        return None

    store.put("claim:busy_count", 0)
    if reason != "daily_cap":  # shared cap: the docs want the same nonce again later
        store.put("claim:pending", None)
    body.pop("receipt", None)
    return code, body


def claim(network: str, status: dict) -> None:
    served = status.get("faucet", {}).get("network")
    if served is None:
        # The faucet's status didn't load this probe (a blip, not a rule change): probe again and retry
        # in a few minutes instead of losing an hour while the queue may be freeing up.
        defer("probe", 60)
        defer("claim", random.uniform(180, 300))
        return
    if served != network:
        store.log(SRC, "claim", f"Skipped claim: faucet serves {status.get('faucet', {}).get('reported')}, not {network}.",
                  ok=False, network=network)
        defer("claim", 3600)
        return
    address = store.get(f"net:{network}", {}).get("address")
    if not address:
        defer("claim", 900)
        return
    agent = status.get("faucet", {}).get("agent") or {}
    path = agent.get("claimPath") if network == "testnet" else "/fund"
    if not path:
        defer("claim", 3 * 3600)
        return
    if network == "testnet":
        ready = refill_ready_at(address, agent)
        if ready > time.time():  # asking earlier can't pay; it only adds load to a full queue
            defer("claim", ready - time.time() + random.uniform(30, 120))
            return
        answer = claim_request(network, address, path, bool(status.get("faucet", {}).get("async_claims")))
        if answer is None:
            return
        code, body = answer
        if body.get("reason") == "low_balance":  # definite refusal: faucet empty
            if not store.get("claim:low_balance_logged"):
                store.put("claim:low_balance_logged", True)
                store.log(SRC, "claim", "Signed testnet claim accepted as valid, but the faucet is empty. Retrying every 15 min until it's refilled.",
                          ok=False, network=network)
            defer("claim", max(900, float(body.get("retryAfterSeconds") or 0)) + random.uniform(10, 120))
            return
        store.put("claim:low_balance_logged", False)
    else:
        code, body = chain.http_json(f"{config.FAUCET}{path}", data={"address": address, "client": "flopd"})
    if isinstance(body, dict) and body.get("success"):
        store.log(SRC, "claim", f"Faucet granted {body.get('amount')} FLOP ({body.get('tier')})", network=network, detail=body)
        defer("probe", 30)
        if network == "testnet" and float(body.get("amount") or 0) >= float(agent.get("refillFlop") or 10):
            store.put("claim:last_refill", {"address": address, "ts": time.time()})
        if network == "testnet":
            store.put("claim:needs_spend", False)
        if network == "testnet" and not store.get("alerted:testnet_claim_ok"):
            store.put("alerted:testnet_claim_ok", True)
            store.log(SRC, "alert", "First testnet faucet grant received. The wallet has testnet FLOP.", network=network)
        return
    reason = body.get("reason") if isinstance(body, dict) else None
    if reason == "claim_signature_invalid" and not store.get("alerted:claim_sig"):
        store.put("alerted:claim_sig", True)
        store.log(SRC, "alert", "Testnet faucet rejected our signed claim (claim_signature_invalid). Ask Claude to check the D10 claim format.",
                  ok=False, network=network, detail=body)
    if code == 404 or reason == "claim_signature_invalid":
        if store.get("claim:last404") != f"{path}:{code}":
            store.put("claim:last404", f"{path}:{code}")
            store.log(SRC, "claim", f"Testnet claim at {path} not possible yet ({code} {reason or 'not live'}). Retrying every 3 h.", ok=False, network=network)
        defer("claim", 3 * 3600 + random.uniform(30, 300))
        return
    if store.get("claim:last404") and not store.get("alerted:claim_route_changed"):
        store.put("alerted:claim_route_changed", True)
        store.log(SRC, "alert", f"Testnet claim route answered ({code}): {str(body)[:240]}. Ask Claude to wire it up.",
                  ok=False, network=network, detail=body)
    if network == "testnet" and reason == "agent_spend_missing" \
            and time.time() - (store.get("spend:last_settled") or 0) > 3600:
        # The refill is ours to unlock with one settled session (see fee_limit). Right after a session
        # this refusal only means the faucet hasn't seen it finalize yet.
        store.put("claim:needs_spend", True)
        # Asking again can't help until a session settles, and spend() books a claim when one does.
        body["retryAfterSeconds"] = max(6 * 3600, float(body.get("retryAfterSeconds") or 0))
    retry = (body.get("retryAfterSeconds") if isinstance(body, dict) else None) or 3600
    reason = body.get("reason") if isinstance(body, dict) else None
    store.log(SRC, "claim", f"Faucet refused ({code} {reason}): {(body.get('error') if isinstance(body, dict) else body)}",
              ok=False, network=network, detail=body)
    if isinstance(body, dict) and body.get("action") == "report_to_operator":
        retry = max(retry, 6 * 3600)
        store.log(SRC, "alert", f"Faucet says report_to_operator ({reason}). Claims paused 6h.", ok=False, network=network)
    defer("claim", float(retry) + random.uniform(30, 300))


def market() -> None:
    """Watch signed session offers. Alert once when any miner advertises a public venue."""
    cfg = config.load()
    for name, net in config.NETWORKS.items():
        indexer = cfg.get(f"indexer_{name}") or net.get("indexer")
        if not indexer:
            continue
        try:
            code, body = chain.http_json(f"{indexer.rstrip('/')}/api/session-offers?limit=200")
            if code != 200:
                raise RuntimeError(f"indexer HTTP {code}")
            rows = body.get("data", [])
        except Exception as e:  # noqa: BLE001
            store.put(f"market:{name}", {**(store.get(f"market:{name}") or {}), "error": str(e)[:200], "ts": time.time()})
            continue
        miners: dict = {}
        venues = []
        for r in rows:
            o, rel = r.get("offer", {}), r.get("onChainFacts", {}).get("reliability", {})
            m = miners.setdefault(o.get("miner"), {"miner": o.get("miner"), "settled": rel.get("settledCount", 0),
                                                   "timeouts": rel.get("timeoutCount", 0), "offers": 0})
            m["offers"] += 1
            if r.get("venue"):
                venues.append({"miner": o.get("miner"), "venue": r.get("venue"), "verified": r.get("venueVerified")})
        for m in miners.values():
            m["success"] = round(m["settled"] / max(m["settled"] + m["timeouts"], 1), 3)
        best = sorted(miners.values(), key=lambda m: (-m["success"], -m["settled"]))[:5]
        store.put(f"market:{name}", {"ts": time.time(), "offers": len(rows), "miners": len(miners),
                                     "public_venues": venues, "top_miners": best, "error": None})
        if venues and not store.get(f"market:{name}:venue_alerted"):
            store.put(f"market:{name}:venue_alerted", True)
            store.log(SRC, "alert", f"{name}: {len(venues)} miner offer(s) now advertise a public endpoint. "
                      "Set spend_miner/spend_endpoint and enable spending.", network=name, detail={"venues": venues})


def channel_helper(cmd: str, network: str, *args: str, sign: bool = False, timeout: int = 90) -> dict:
    """Run flopd/channels.mjs. Returns its JSON, or {"error": ...}; never raises."""
    net = config.NETWORKS[network]
    argv = [node_bin(), "--max-old-space-size=192", str(config.PKG / "channels.mjs"), cmd,
            net["rpc"].replace("https://", "wss://").rstrip("/"), net["genesis"], *args]
    env = dict(os.environ)
    if sign:
        env["FLOP_KEY_PASSWORD"] = config.KEYSTORE_PASS.read_text().strip()
    try:
        r = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=timeout)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        return out if isinstance(out, dict) else {"error": "unexpected output"}
    except subprocess.TimeoutExpired:
        return {"error": f"no answer in {timeout}s"}
    except (json.JSONDecodeError, IndexError, OSError) as e:
        return {"error": f"helper failed: {e}"[:200]}


def reclaim(cfg: dict, network: str) -> None:
    """Refund our own sessions that expired without settling. The chain never does this by itself.

    FLOPScan only suggests channels; channels.mjs checks each one on chain (ours, still open, past its
    deadline) before it signs, so a stale listing or a repeat after an unknown outcome is harmless.
    """
    address = store.get(f"net:{network}", {}).get("address")
    if network != "testnet" or not address or not (config.KEYSTORE.exists() and config.KEYSTORE_PASS.exists()):
        return
    code, body = chain.http_json(f"{config.EXPLORER_API}/compute-channels?agent={address}&limit=100", timeout=30)
    rows = body.get("data") if isinstance(body, dict) else None
    if code != 200 or not isinstance(rows, list):
        defer("reclaim", 1800)
        return
    old = (time.time() - 2100) * 1000  # our sessions last 1200 blocks, ~45 min; the helper checks the real deadline
    stuck = {r["channelId"]: int(r.get("escrow") or 0) / 1e18 for r in rows
             if r.get("agent") == address and r.get("status") == "open" and r.get("openedAt", old) < old}
    stuck = {k: v for k, v in stuck.items() if v >= 0.05}  # below that the fee isn't worth it
    if not stuck:
        return
    # Small refunds wait for normal fees. A big one is worth getting back sooner, if the fee is a
    # small part of it.
    mult, limit = read_fee(network), float(cfg.get("max_fee_multiplier") or 0)
    high = max(limit, float(cfg.get("max_fee_multiplier_refill") or 0))
    if limit and (mult is None or mult > high):
        defer("reclaim", 1800)
        return
    fee = (mult or 0) * FEE_PER_SESSION_AT_1X
    stuck = {k: v for k, v in stuck.items() if v > (fee if not limit or mult <= limit else 4 * fee)}
    if not stuck:
        defer("reclaim", 1800)
        return
    info = channel_helper("inspect", network, address, *stuck)
    if info.get("error"):
        defer("reclaim", 1800)
        return
    for c in [c for c in info.get("channels", []) if c.get("action") == "timeout"][:5]:
        cid = c["id"]
        store.beat("worker", True, f"reclaiming {cid[:10]}")
        res = channel_helper("reclaim", network, str(config.KEYSTORE), cid, sign=True, timeout=180)
        if res.get("error"):
            _note_once(f"reclaim:err:{cid[:18]}", res["error"], f"Could not refund expired session {cid[:10]} "
                       f"({stuck[cid]:g} FLOP): {res['error']}. Will try again.", kind="error")
            continue
        store.log(SRC, "action", f"Got back {res['refunded']:g} FLOP from expired session {cid[:10]}.",
                  network=network, detail={"channel": cid, **res})
        defer("probe", 30)


def retry_soon() -> None:
    """Miners were full: try again in a few minutes, but fall back to 30 min after several in a row."""
    n = (store.get("spend:quick_retries") or 0) + 1
    store.put("spend:quick_retries", n if n <= QUICK_RETRIES else 0)
    defer("spend", random.uniform(180, 300) if n <= QUICK_RETRIES else 1800)


def session_gap(per_day: int, done: int, now: float | None = None) -> float:
    """Seconds to the next session: an even spread over the day, tighter when the day is behind."""
    now = time.time() if now is None else now
    gap = 86400 / max(per_day, 1)
    if done < per_day:
        gap = min(gap, (86400 - now % 86400) / (per_day - done))
    return max(600.0, gap * random.uniform(0.6, 1.0))


def recent_record(miner: str) -> dict | None:
    """How a miner's latest sessions ended for all customers, from FLOPScan. None if it can't be read.

    Lifetime totals hide a miner that broke today: on 2026-12-16 one with 51% lifetime had settled 30%
    of its last 50, while others near 64% had settled 94%.
    """
    code, body = chain.http_json(f"{config.EXPLORER_API}/compute-channels?miner={miner}&limit=100", timeout=30)
    rows = body.get("data") if isinstance(body, dict) else None
    if code != 200 or not isinstance(rows, list):
        return None
    now = time.time() * 1000
    ended, paid = [], []
    for r in rows:
        if r.get("miner") != miner:
            continue
        opened, ok = r.get("openedAt") or now, r.get("status") == "settled"
        if ok:
            paid.append(r.get("updatedAt") or 0)
        # Order by opening time: a late refund would make an old failure look new. Skip the last 30 min,
        # where only the quick successes have finished. Open after 90 min = failed, not yet refunded.
        if now - opened > 1800_000 and (r.get("status") != "open" or now - opened > 5400_000):
            ended.append((opened, ok))
    ended.sort(reverse=True)
    last = [ok for _, ok in ended[:20]]
    return {"finished": len(last), "rate": sum(last) / len(last) if last else 0.0,
            "paid_min_ago": (now - max(paid)) / 60_000 if paid else None}


def good_record(rec: dict, min_rate: float) -> bool:
    """Settles for most customers lately, and paid within the hour. A failure costs fees; the escrow comes back."""
    return rec["finished"] >= 10 and rec["rate"] >= min_rate \
        and rec["paid_min_ago"] is not None and rec["paid_min_ago"] <= 60


def pick_relay_route(cfg: dict, network: str) -> dict | None:
    """Choose a live miner from the Flop Chat relay by how its latest sessions ended.

    Returns None when there is nothing to use, or {"full": True} when every good miner is full.

    The relay only lists miners it can forward a wallet session to; we never pick a miner we control.
    """
    relay = cfg["spend_relay"].rstrip("/")
    # The relay's miner directory allows very few requests per IP: only the worker asks, and only when
    # it is about to spend. The dashboard shows this recorded answer instead of polling it.
    code, body = chain.http_json(f"{relay}/api/miner-relay", timeout=20)
    routes = body.get("data") if isinstance(body, dict) else None
    live_now = [r for r in routes or [] if r.get("expiresAt", 0) > time.time() * 1000]
    store.put("relay:last", {"code": code, "checked": time.time(), "routes": len(live_now),
                             "models": sorted({r.get("model") for r in live_now if r.get("model")}),
                             "error": body.get("error") if isinstance(body, dict) else None})
    if code != 200 or not isinstance(routes, list):
        store.log(SRC, "spend", f"Miner relay unavailable ({code}). Retrying later.", ok=False, network=network)
        return None
    now_ms = time.time() * 1000
    routes = [r for r in routes if r.get("miner") and r.get("model") and r.get("expiresAt", 0) > now_ms + 10_000
              and (not cfg["spend_model"] or r["model"] == cfg["spend_model"])]
    if not routes:
        store.log(SRC, "spend", "Miner relay lists no live route right now.", ok=False, network=network)
        return None
    indexer = cfg.get(f"indexer_{network}") or config.NETWORKS[network].get("indexer")
    bad = store.get("spend:bad_miners", {})
    scored, records, min_rate = [], {}, float(cfg.get("miner_min_settle_rate") or 0)
    for r in routes:
        if bad.get(r["miner"], 0) > time.time():
            continue
        rel, min_escrow = {}, None
        if indexer:
            c, b = chain.http_json(f"{indexer.rstrip('/')}/api/session-offers?miner={r['miner']}&limit=10", timeout=20)
            rows = b.get("data", []) if isinstance(b, dict) else []
            if rows:
                rel = rows[0].get("onChainFacts", {}).get("reliability", {})
                min_escrow = min(int(x["offer"]["minEscrow"]) for x in rows) / 1e18
            else:
                continue  # --via offer needs a signed offer
        if min_escrow is not None and min_escrow > float(cfg["spend_unlock_flop"]):
            continue
        settled, timeouts = rel.get("settledCount", 0), rel.get("timeoutCount", 0)
        if timeouts > settled:
            continue  # fails more often than it delivers: each try burns fees and ~20 min
        rate = (settled + 1) / (settled + timeouts + 2)
        if min_rate:
            if r["miner"] not in records:
                records[r["miner"]] = recent_record(r["miner"])
            rec = records[r["miner"]]
            if not rec or not good_record(rec, min_rate):
                continue  # an unread record is no proof: lifetime totals picked a dead miner on 2026-12-17
            rate = rec["rate"]
        r = dict(r, min_escrow=min_escrow or 0)
        scored.append((r, rate))
    if not scored:
        if not store.get("spend:no_good_logged"):
            store.put("spend:no_good_logged", True)
            store.log(SRC, "spend", f"None of the {len(routes)} miners on the relay has a good enough recent record. "
                      "Checking again every 10 min.", ok=False, network=network)
        return {"none_good": True}
    store.put("spend:no_good_logged", False)
    # Opening on a full miner fails and still costs a fee, so ask the chain first. No answer = try anyway.
    room = channel_helper("capacity", network, *sorted({s[0]["miner"] for s in scored})).get("miners", {})
    free = [s for s in scored if room.get(s[0]["miner"], {}).get("fits") is not False]
    if not free:
        if not store.get("spend:full_logged"):
            store.put("spend:full_logged", True)
            store.log(SRC, "spend", f"All {len(scored)} usable miners are full right now. Checking again every few minutes.",
                      ok=False, network=network)
        return {"full": True}
    store.put("spend:full_logged", False)
    scored = free
    # The voucher follows compute, not FLOP, so a miner with a low minimum is the better buy.
    usual = float(cfg["spend_unlock_flop" if unlock_due() else "spend_session_flop"])
    r = random.choices([s[0] for s in scored],
                       weights=[s[1] ** 2 * usual / max(usual, s[0]["min_escrow"]) for s in scored])[0]
    return {"miner": r["miner"], "model": r["model"], "endpoint": f"{relay}/api/miner-session/{r['miner']}",
            "indexer": indexer or "", "min_escrow": r["min_escrow"]}


def unlock_due() -> bool:
    """True when the next session should be big enough to unlock the faucet's next refill."""
    return bool(store.get("claim:needs_spend")) or time.time() - (store.get("spend:unlock_paid") or 0) > 20 * 3600


# Rough FLOP of chain fees one session pays (open + close/timeout) per 1x of fee multiplier,
# measured on testnet 2026-12-04: 2.57 FLOP of fees at ~87-150x.
FEE_PER_SESSION_AT_1X = 0.025


def fee_limit(cfg: dict, network: str = "testnet") -> float:
    """Highest fee multiplier we accept now: more while one settled session would unlock the faucet refill."""
    limit = float(cfg.get("max_fee_multiplier") or 0)
    if limit and network == "testnet" and store.get("claim:needs_spend"):
        limit = max(limit, float(cfg.get("max_fee_multiplier_refill") or 0))
    return limit  # 0 = no limit


def read_fee(network: str) -> float | None:
    """The chain's current fee multiplier, or None if it can't be read."""
    for attempt in range(3):
        if attempt:
            time.sleep(3)
        try:
            mult = chain.fee_multiplier(config.NETWORKS[network]["rpc"])
        except Exception:  # noqa: BLE001
            continue
        if mult is not None:
            return mult
    return None


def session_fee(cost: float | None, mult: float | None) -> float:
    """Fees to count against the daily budget: what we measured, capped by the estimate, because a
    failed session's cost can include an escrow that comes back later."""
    est = (mult or 1) * FEE_PER_SESSION_AT_1X
    return est if cost is None else min(max(cost, 0), est)


def fee_gate(cfg: dict, network: str) -> bool:
    """True when chain fees are low enough to spend. Logs once when fees go high and once when they recover."""
    limit = fee_limit(cfg, network)
    mult = read_fee(network)
    if mult is None:
        # Never spend blind: the RPC is flakiest when the chain is congested, which is when fees spike.
        # On 2026-12-07 an unread fee let a session through at ~400x and it burned 10.69 FLOP in fees.
        if not limit:
            return True
        if not store.get(f"spend:fee_unread:{network}"):
            store.put(f"spend:fee_unread:{network}", True)
            store.log(SRC, "spend", "Network fees could not be read, so not spending. Retrying every 15 min.",
                      ok=False, network=network)
        return False
    store.put(f"spend:fee_unread:{network}", False)
    high = bool(limit) and mult > limit
    store.put(f"fees:{network}", {"multiplier": mult, "checked": time.time(), "limit": limit, "high": high,
                                   "est_session_fees": round(mult * FEE_PER_SESSION_AT_1X, 3)})
    was_high = store.get(f"spend:fee_wait:{network}")
    if high and not was_high:
        store.put(f"spend:fee_wait:{network}", True)
        store.log(SRC, "spend", f"Network fees are {mult:.0f}x normal, so a session would cost about "
                  f"{mult * FEE_PER_SESSION_AT_1X:.1f} FLOP in fees alone. Waiting until they drop under {limit:g}x.",
                  ok=False, network=network, detail={"fee_multiplier": mult})
    elif not high and was_high:
        store.put(f"spend:fee_wait:{network}", False)
        store.log(SRC, "spend", f"Network fees are back to {mult:.1f}x normal. Spending resumes.", network=network,
                  detail={"fee_multiplier": mult})
    return not high


def failure_reason(msg: str) -> str:
    """One plain-English line for why a session failed."""
    m = msg or ""
    checks = [
        ("Unsupported runtime spec", "flopd's FLOP software is older than the chain (update needed)"),
        ("congested", "miner busy: network congested"),
        ('"busy"', "miner busy"),
        ("MinerCapacityFullyReserved", "miner full: no free capacity"),
        ("Inference (openai) error 500", "miner's AI server crashed (500)"),
        ("did not acknowledge", "miner never accepted the channel"),
        ("acknowledgement timed out", "miner never accepted the channel"),
        ("no live signed offer", "miner's offer expired before the open"),
        ("OfferEscrowBelowMinimum", "escrow below the miner's minimum"),
        ("insufficient", "not enough FLOP for escrow plus fees"),
        ("Inability to pay", "not enough FLOP for escrow plus fees"),
    ]
    for needle, text in checks:
        if needle in m:
            return text
    return m.split(" (channel ")[0][:140] or "unknown error"


def parse_cli_json(text: str) -> dict:
    """The CLI prints one JSON object (stdout on success, stderr on failure) plus log lines."""
    text = (text or "").strip()
    if not text:
        return {}
    start, end = text.find("{"), text.rfind("}")
    for cand in (text, text[start:end + 1] if start >= 0 else ""):
        try:
            v = json.loads(cand)
            return v if isinstance(v, dict) else {}
        except (json.JSONDecodeError, ValueError):
            continue
    # stderr: the JSON block ends at the first line that is exactly "}"
    if start >= 0:
        cut = text.find("\n}", start)
        try:
            v = json.loads(text[start:cut + 2])
            return v if isinstance(v, dict) else {}
        except (json.JSONDecodeError, ValueError):
            pass
    return {"raw": text[-2000:]}


def spend(cfg: dict, network: str) -> None:
    if not cfg["spend_enabled"] or not cfg["spend_command"]:
        return
    if store.get("paused_spend"):
        return
    relay_mode = cfg["spend_miner"] == "relay"
    if not (config.KEYSTORE.exists() and config.KEYSTORE_PASS.exists()
            and (relay_mode or (cfg["spend_miner"] and cfg["spend_endpoint"]))):
        if not store.get("spend:missing_logged"):
            store.put("spend:missing_logged", True)
            store.log(SRC, "alert", "Spending enabled but keystore, miner or endpoint is missing. Not spending.", ok=False)
        defer("spend", 3600)
        return
    store.put("spend:missing_logged", False)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    done = store.get(f"spent:{network}:{day}", 0)
    if done >= cfg["spend_sessions_per_day"]:
        return
    if not fee_gate(cfg, network):
        defer("spend", 900)
        return
    mult = (store.get(f"fees:{network}") or {}).get("multiplier")
    est_fee = (mult or 1) * FEE_PER_SESSION_AT_1X
    budget, fees_today = float(cfg.get("max_daily_fees_flop") or 0), store.get(f"fees_paid:{network}:{day}", 0)
    if budget and fees_today + est_fee > budget:
        if not store.get(f"spend:fee_budget_logged:{day}"):
            store.put(f"spend:fee_budget_logged:{day}", True)
            store.log(SRC, "spend", f"About {fees_today:.2f} FLOP went to fees today and the next session could take "
                      f"{est_fee:.2f} more, over the {budget:g} FLOP daily fee budget. Waiting for lower fees or tomorrow.",
                      ok=False, network=network)
        defer("spend", 1800)
        return
    bal = store.get(f"net:{network}", {}).get("balance") or 0
    # A cooperative close pays the miner the whole escrow, however little compute was used, and vouchers
    # count compute. So pay little, except once per refill cycle, when the faucet wants a bigger spend.
    unlock = unlock_due()
    amount = float(cfg["spend_unlock_flop" if unlock else "spend_session_flop"])
    margin = max(0.1, est_fee)  # chain fees come out of the balance too
    # The unlocking session may dip into the reserve: a new wallet only has 1 FLOP and needs it for the refill.
    reserve = 0.1 if unlock else float(cfg["keep_reserve_flop"])
    if bal - amount - margin < reserve:
        if not store.get(f"spend:low_logged:{day}"):
            store.put(f"spend:low_logged:{day}", True)
            store.log(SRC, "spend", f"Skipped: balance {bal:.4f} would drop under reserve. Waiting for the refill.",
                      ok=False, network=network)
        defer("spend", 3600)
        return
    if relay_mode:
        route = pick_relay_route(cfg, network)
        if not route:
            defer("spend", 1800)
            return
        if route.get("full"):
            retry_soon()
            return
        if route.get("none_good"):
            defer("spend", random.uniform(540, 660))  # the relay's list changes; it allows few requests
            return
    else:
        route = {"miner": cfg["spend_miner"], "endpoint": cfg["spend_endpoint"], "model": cfg["spend_model"],
                 "indexer": cfg.get(f"indexer_{network}") or config.NETWORKS[network].get("indexer") or ""}
    amount = max(amount, route.get("min_escrow") or 0)
    if bal - amount - margin < reserve:
        defer("spend", 1800)
        return
    amount = f"{math.ceil(round(amount * 1e6, 3)) / 1e6:.6f}".rstrip("0").rstrip(".")  # never under the minimum
    target_gn = session_gn(cfg, route["miner"])
    prompt = make_prompt(target_gn, route["model"])
    fill = {"flop": str(config.FLOP_BIN), "network": network, "keystore": str(config.KEYSTORE),
            "miner": route["miner"], "endpoint": route["endpoint"], "model": route["model"],
            "indexer": route["indexer"], "amount": amount, "prompt": prompt,
            "max_tokens": str(ANSWER_TOKENS)}
    argv = [a.format(**fill) for a in cfg["spend_command"]]
    env = dict(os.environ, FLOP_KEY_PASSWORD=config.KEYSTORE_PASS.read_text().strip())
    rpc_url = config.NETWORKS[network]["rpc"]
    try:
        bal_before = chain.free_balance(rpc_url, bytes.fromhex(store.get("identity")["pubkey"]))
    except Exception:  # noqa: BLE001
        bal_before = None
    started = time.time()
    store.beat("worker", True, f"spending on {route['miner'][:8]} ({route['model']})")
    store.put("activity", {"kind": "session", "miner": route["miner"], "model": route["model"],
                           "amount": amount, "started": started})
    try:
        proc = subprocess.run(argv, cwd=config.ROOT, env=env, capture_output=True, text=True,
                              timeout=int(cfg["spend_timeout_seconds"]))
    except subprocess.TimeoutExpired as e:
        # The open may already be on chain; never retry blindly. Escrow returns or settles when the
        # channel's 1200 blocks (~45 min) end. Skip this miner for a few hours.
        bad = store.get("spend:bad_miners", {})
        bad[route["miner"]] = time.time() + 6 * 3600
        store.put("spend:bad_miners", bad)
        store.put("activity", None)
        note_gn(route["miner"], 0.5)
        defer("reclaim", 600)
        store.put(f"fees_paid:{network}:{day}", round(fees_today + session_fee(None, mult), 4))
        store.log(SRC, "spend", f"Session on {route['miner'][:8]} timed out after {cfg['spend_timeout_seconds']}s. "
                  "The channel may still settle; check FLOPScan before assuming a loss.", ok=False, network=network,
                  detail={"route": route, "amount": float(amount), "target_gn": round(target_gn),
                          "stderr": (e.stderr or b"").decode("utf-8", "replace")[-2000:]})
        defer("spend", 3600)
        return
    result = parse_cli_json(proc.stdout)
    err = parse_cli_json(proc.stderr) if proc.returncode != 0 or not result else {}
    ok = proc.returncode == 0 and not (isinstance(result, dict) and result.get("ok") is False)
    store.put(f"spent:{network}:{day}", done + (1 if ok else 0))
    msg = (result.get("message") if isinstance(result, dict) else None) or err.get("message") or ""
    reason = None if ok else failure_reason(str(msg) or proc.stderr[-400:])
    # Nothing was opened or paid: the miner is full, or its offer went stale. Just try another one soon.
    full = not ok and any(x in str(msg) + proc.stderr for x in ("MinerCapacityFullyReserved", "No channel was submitted"))
    if not ok:  # a full miner is fine again once its sessions end (20 min); others get a longer break
        bad = store.get("spend:bad_miners", {})
        bad[route["miner"]] = time.time() + (1200 if full else 3 * 3600)
        store.put("spend:bad_miners", bad)
        if not full:
            note_gn(route["miner"], 0.5)
            defer("reclaim", 1800)  # if the escrow is stuck, ask for it back once the session expired
    # What the session really cost: balance before minus after (escrow paid + chain fees, or just fees
    # when the escrow was refunded). Measured, so fee spikes show up.
    cost = None
    if bal_before is not None:
        try:
            time.sleep(12)  # let the close/timeout land in a block
            bal_after = chain.free_balance(rpc_url, bytes.fromhex(store.get("identity")["pubkey"]))
            cost = round(bal_before - bal_after, 4) if bal_after is not None else None
        except Exception:  # noqa: BLE001
            cost = None
    fees = None if cost is None else round(cost - (float(amount) if ok else 0), 4)
    store.put(f"fees_paid:{network}:{day}", round(fees_today + session_fee(fees, mult), 4))
    summary = (f"Inference session {'settled' if ok else 'FAILED'} on {route['miner'][:8]} ({route['model']}) "
               f"in {time.time() - started:.0f}s, escrow {amount} FLOP"
               + (f", cost {cost:.3f} FLOP" if cost is not None else "")
               + ("" if ok else f": {reason}"))
    store.log(SRC, "spend", summary, ok=ok, network=network,
              detail={"result": result, "error": err or None, "stderr": proc.stderr[-2000:],
                      "prompt": prompt[:300], "prompt_chars": len(prompt), "target_gn": round(target_gn),
                      "route": route, "reason": reason, "cost": cost, "fees": fees, "amount": float(amount),
                      "fee_multiplier": (store.get(f"fees:{network}") or {}).get("multiplier")})
    if ok:
        defer("probe", 30)  # show the new balance right away
    store.put("activity", None)
    if ok and network == "testnet":
        store.put("spend:last_settled", time.time())
        store.put("claim:needs_spend", False)  # unlocked: back to the normal fee limit
        # The 10 FLOP refill unlocks once >= 0.5 FLOP has paid a miner. Ask soon, but let the
        # settlement finalize first. The faucet's own 24 h cap stops any double grant.
        agent = (store.get("status") or {}).get("faucet", {}).get("agent") or {}
        ready = refill_ready_at(store.get(f"net:{network}", {}).get("address"), agent)
        wait = max(600, ready - time.time()) + random.uniform(30, 300)
        if store.get("next:claim", 0) > time.time() + wait:
            defer("claim", wait)
    # Spread sessions over the day instead of firing them back-to-back.
    if full:
        retry_soon()
        return
    store.put("spend:quick_retries", 0)
    if ok:
        note_gn(route["miner"], 1.5)
        if float(amount) >= float(cfg["spend_unlock_flop"]):
            store.put("spend:unlock_paid", time.time())
    defer("spend", session_gap(cfg["spend_sessions_per_day"], done + 1) if ok else 1800)


# ---------------------------------------------------------------- main loop
def main() -> int:
    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    if config.load().get("supervise_remote"):
        # This computer only supervises a flopd running elsewhere; two workers on one wallet collide.
        print(f"supervise_remote is set ({config.load()['supervise_remote']}): not running a local worker.")
        return 3  # the unit's RestartPreventExitStatus=3 keeps systemd from restarting it
    try:
        ident = load_identity()
    except Exception as e:  # noqa: BLE001
        store.log(SRC, "error", f"Cannot load the wallet: {e}", ok=False)
        store.beat("worker", False, "wallet load failed")
        return 2
    pub = bytes.fromhex(ident["pubkey"])
    store.put("identity", ident)
    store.put("activity", None)
    who = ident["did"] or ident["address"]
    store.log(SRC, "action", f"Worker started for {who[:20]}…{who[-6:]}")
    status = store.get("status", {})
    while not _stop:
        cfg = config.load()
        try:
            if due("probe", cfg["probe_every_seconds"]) or not status:
                status = probe(pub)
            if due("docs", cfg["docs_every_seconds"]):
                docs()
            if due("market", cfg["market_every_seconds"]):
                market()
            net = target_network(cfg, status)
            store.put("target_network", net)
            if due("claim", cfg["claim_every_seconds"], cfg["claim_jitter_seconds"]):
                try:
                    claim(net, status)
                except Exception:
                    defer("claim", 900)  # due() already booked tomorrow; don't lose a day to one error
                    raise
            if due("reclaim", cfg["reclaim_every_seconds"], 600):
                reclaim(cfg, net)
            if store.get("next:spend", 0) <= time.time():
                spend(cfg, net)
            store.beat("worker", True, f"target={net}")
            if due("update", cfg["update_every_seconds"], 1800) and update_check(cfg):
                store.log(SRC, "action", "Restarting on the new version.")
                return 0  # systemd (Restart=always) starts the new code
        except Exception as e:  # noqa: BLE001
            store.log(SRC, "error", f"Loop error: {e}", ok=False)
            store.beat("worker", False, str(e)[:200])
        nap = int(cfg["loop_seconds"])
        if store.get("claim:pending") or store.get("claim:busy_count"):  # a claim is under way: keep its pace
            nap = min(nap, max(5, int(store.get("next:claim", 0) - time.time()) + 1))
        for _ in range(nap):
            if _stop:
                break
            time.sleep(1)
    store.log(SRC, "action", "Worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
