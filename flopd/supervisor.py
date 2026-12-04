"""LLM supervisors: Haiku first, Grok as backup. Neither ever sees a key.

  python -m flopd.supervisor review   # health + strategy review of the worker log
  python -m flopd.supervisor xwatch   # scan X / official sources for announcements

review: Haiku (high effort) -> on failure/timeout -> Grok.
xwatch: Grok (native X search) -> on failure -> Haiku with web search.

Models get a read-only context bundle and web/X search tools only: no shell,
no file access. They answer in JSON, and only allowlisted actions are applied.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time

from . import chain, config, store

ALLOWED_ACTIONS = {"pause_spend", "resume_spend", "none"}

REVIEW_SCHEMA = {
    "type": "object",
    "required": ["health", "summary", "alerts", "actions", "opportunities"],
    "properties": {
        "health": {"type": "string", "enum": ["ok", "warn", "fail"]},
        "summary": {"type": "string"},
        "alerts": {"type": "array", "items": {"type": "string"}},
        "actions": {"type": "array", "items": {
            "type": "object", "required": ["action", "reason"],
            "properties": {"action": {"type": "string", "enum": sorted(ALLOWED_ACTIONS)},
                           "reason": {"type": "string"}}}},
        "opportunities": {"type": "array", "items": {"type": "string"}},
    },
}

XWATCH_SCHEMA = {
    "type": "object",
    "required": ["posts", "scoring_activation_announced", "testnet_agent_faucet_open",
                 "self_verified_faucet_open", "rule_changes", "summary"],
    "properties": {
        "posts": {"type": "array", "items": {
            "type": "object", "required": ["url", "date", "summary", "category"],
            "properties": {"url": {"type": "string"}, "date": {"type": "string"},
                           "summary": {"type": "string"},
                           "category": {"type": "string", "enum": [
                               "activation", "launch", "faucet", "agent_rules", "airdrop", "outage",
                               "creator_program", "scam_warning", "other"]}}}},
        "scoring_activation_announced": {"type": "boolean"},
        "activation_block": {"type": ["string", "null"]},
        "testnet_agent_faucet_open": {"type": "boolean"},
        "self_verified_faucet_open": {"type": "boolean"},
        "rule_changes": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}

GROK_TOOLS = "web_search,web_fetch"  # grok build: web_search also covers X; other names are rejected


# ------------------------------------------------------------------ where state lives
class LocalState:
    """The supervisor runs next to the worker: read and write the local store."""

    get = staticmethod(store.get)
    put = staticmethod(store.put)
    beat = staticmethod(store.beat)

    @staticmethod
    def log(source, kind, summary, ok=True, detail=None):
        store.log(source, kind, summary, ok=ok, detail=detail)

    @staticmethod
    def bundle() -> dict:
        return bundle()

    @staticmethod
    def report(job: str, who: str, data: dict) -> None:
        _write_report(job, who, data)


class RemoteState:
    """The worker runs elsewhere (e.g. Fly.io): read its state and send results through its dashboard.

    Config: "supervise_remote": "https://<app>.fly.dev"; password in flopd/var/.remote-dashboard-pass.
    """

    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.password = REMOTE_PASS.read_text(encoding="utf-8").strip()
        code, body = self._call("GET", "/api/supervisor/context")
        if code != 200 or not isinstance(body, dict):
            raise RuntimeError(f"remote dashboard {self.url} answered {code}: {str(body)[:200]}")
        self.ctx = body

    def _call(self, method: str, path: str, data=None):
        import base64
        from urllib.error import HTTPError, URLError
        from urllib.request import Request, urlopen
        req = Request(self.url + path, method=method,
                      data=json.dumps(data, default=str).encode() if data is not None else None,
                      headers={"User-Agent": chain.UA, "Content-Type": "application/json", "X-Flopd": "1",
                               "Authorization": "Basic " + base64.b64encode(f"flopd:{self.password}".encode()).decode()})
        try:
            with urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read() or b"null")
        except HTTPError as e:
            return e.code, e.read(2000).decode("utf-8", "replace")
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            return 0, str(e)

    def _send(self, op: dict) -> None:
        code, body = self._call("POST", "/api/supervisor/ops", [op])
        if code != 200:
            print(f"remote op {op.get('op')} failed: {code} {str(body)[:200]}", file=sys.stderr)

    def get(self, key, default=None):
        v = (self.ctx.get("kv") or {}).get(key)
        return default if v is None else v

    def put(self, key, value):
        self.ctx.setdefault("kv", {})[key] = value
        self._send({"op": "put", "key": key, "value": value})

    def beat(self, component, ok=True, note=""):
        self._send({"op": "beat", "component": component, "ok": ok, "note": note})

    def log(self, source, kind, summary, ok=True, detail=None):
        self._send({"op": "log", "source": source, "kind": kind, "summary": summary, "ok": ok, "detail": detail})

    def bundle(self) -> dict:
        return self.ctx["bundle"]

    def report(self, job, who, data):
        _write_report(job, who, data)  # local copy too
        self._send({"op": "report", "job": job, "who": who, "data": data})


REMOTE_PASS = config.VAR / ".remote-dashboard-pass"
S = LocalState()


# ------------------------------------------------------------------ runners
def _extract_json(text: str):
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        return json.loads(m.group(0))
    raise ValueError("no JSON object in model output")


def run_haiku(prompt: str, schema: dict, timeout: int) -> dict:
    argv = ["claude", "-p", prompt, "--model", "haiku", "--effort", "high",
            "--output-format", "json", "--json-schema", json.dumps(schema),
            "--permission-mode", "dontAsk", "--allowedTools", "WebFetch", "WebSearch",
            "--disallowedTools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "NotebookEdit", "Agent",
            "--no-session-persistence", "--strict-mcp-config"]
    proc = subprocess.run(argv, cwd=config.SANDBOX, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"claude exit {proc.returncode}: {(proc.stderr or proc.stdout)[-400:]}")
    outer = json.loads(proc.stdout)
    if outer.get("is_error"):
        raise RuntimeError(f"claude error: {str(outer.get('result'))[:400]}")
    data = outer.get("structured_output") or _extract_json(outer.get("result", ""))
    data["_cost_usd"] = outer.get("total_cost_usd")
    return data


def run_grok(prompt: str, schema: dict, timeout: int) -> dict:
    argv = ["grok", "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(schema),
            "--tools", GROK_TOOLS, "--effort", "high", "--max-turns", "25"]
    proc = subprocess.run(argv, cwd=config.SANDBOX, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"grok exit {proc.returncode}: {(proc.stderr or proc.stdout)[-400:]}")
    outer = json.loads(proc.stdout)
    data = outer.get("structured_output") or outer.get("structuredOutput") or _extract_json(outer.get("text", ""))
    data["_cost_usd"] = outer.get("total_cost_usd")
    return data


def run_chain(job: str, order: list[tuple[str, callable]], prompt: str, schema: dict) -> tuple[str, dict] | None:
    timeout = int(config.load()["llm_timeout_seconds"])
    for name, fn in order:
        started = time.time()
        try:
            data = fn(prompt, schema, timeout)
            S.beat(name, True, f"{job} ok in {time.time() - started:.0f}s")
            return name, data
        except Exception as e:  # noqa: BLE001  (timeouts, rate limits, bad JSON)
            S.beat(name, False, f"{job}: {str(e)[:200]}")
            S.log(name, "error", f"{job} failed on {name}, falling back: {str(e)[:300]}", ok=False)
    S.log("supervisor", "alert", f"{job}: every model failed. Worker keeps running without supervision.", ok=False)
    return None


# ------------------------------------------------------------------ jobs
def bundle() -> dict:
    cfg = config.load()
    day = time.time() - 86400
    return {
        "now_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "identity_did": (store.get("identity") or {}).get("did"),
        "target_network": store.get("target_network"),
        "status": store.get("status"),
        "networks": {n: store.get(f"net:{n}") for n in config.NETWORKS},
        "docs": {k: store.get(f"doc:{k}") for k in ("faq_counting", "faq_self", "faq_now", "testnet_status", "airdrop_agents")},
        "config": {k: v for k, v in cfg.items() if k != "spend_command"}
                  | {"spend_ready": bool((cfg["spend_miner"] == "relay" or (cfg["spend_miner"] and cfg["spend_endpoint"]))
                                    and config.KEYSTORE.exists())},
        "market": {n: store.get(f"market:{n}") for n in config.NETWORKS},
        "spend_paused": bool(store.get("paused_spend")),
        "heartbeats": store.heartbeats(),
        "events_24h": [{k: e[k] for k in ("ts", "source", "kind", "network", "ok", "summary")}
                       for e in store.recent(150, since=day)],
        "last_xwatch": store.get("xwatch:last"),
        "previous_alerts": [e["summary"] for e in store.recent(40, kinds=("alert",), since=time.time() - 2 * 86400)],
    }


REVIEW_PROMPT = """You supervise an automated FLOP Network testnet *agent* participant.
Goal: maximise the agent's genesis-airdrop share legitimately. Agents earn pro rata to
compute purchased in SETTLED inference sessions during the SCORED phase only; faucet
grants and holding earn nothing; devnet earns nothing; one participant per person;
self-dealing or manufactured activity forfeits everything. Missing scored days is
unrecoverable (no backfill).

Established facts (verified 2026-12-02; do not re-litigate): the scored phase IS live since
testnet block 448,897 (30 Nov 2026) per the faucet's rewardGuidance and @flop_labs; the docs
FAQ and flop.finance/testnet pages saying "unscored" are stale. The worker pays independent
miners through the official Flop Chat relay (chat.flop.network/api/miner-session/<miner>),
which only lists miners we do not control; spend_miner "relay" means it picks one per session.
Escrow is paid in full on cooperative close (~0.06 FLOP fees per open), so balance drops of
about spend_amount_flop + fees per settled session are expected. Haiku and Grok run every 3 h,
so only the worker and dashboard heartbeats count toward the 20-min staleness rule.

Below is the worker's state (JSON). Judge:
1. health: is the worker alive, probing, claiming, spending, settling? A worker/dashboard heartbeat >20 min old = fail.
2. alerts: ONLY new things the human must act on now (scoring activated, faucet opened,
   Self tier live, settlements failing, worker down). Do NOT repeat standing facts or
   anything already in previous_alerts; put standing facts in summary. Usually empty.
3. actions: only "pause_spend", "resume_spend", or "none". Pause ONLY when FLOP is actually
   being lost: the balance falls by more than fees across sessions that did not settle (escrow
   not refunded), or a settled session returned nothing. Failed sessions that were refused,
   never opened, or timed out and refunded (TIMED_OUT_REFUNDED, MinerCapacityFullyReserved,
   miner 500s, no live route, relay 429, no usable offer) are the miners' side and cost only
   fees: do NOT pause for them, however many. Usually "none".
4. opportunities: concrete, legitimate ways to earn more (bigger faucet tiers, timing, rule
   changes). You may verify against official sources (flop.finance, ask.flop.finance,
   docs.flop.network, @flop_labs) with web search. Never suggest multiple wallets.
Be terse. Do not invent facts.

STATE:
"""

XWATCH_PROMPT = """Search X (and only official sources) for FLOP Network testnet news.
Official accounts: @flop_labs (primary), @CryptoHayes (Arthur Hayes, CEO). Official sites:
flop.finance, ask.flop.finance, docs.flop.network, flop.network. Ignore unofficial guides
and anyone offering faucets, claims or airdrop checkers (likely scams; flag as scam_warning
only if they impersonate FLOP).

Look at posts since {since} UTC. Report:
- each relevant post (url, date, one-line summary, category). Category "activation" means ONLY
  the scored phase / voucher-earning activation block. General "testnet is live" news = "launch".
- whether the SCORED phase / voucher earning activation block has been announced (+ block)
- whether a TESTNET faucet for agents is open
- whether the verified-human (Self) faucet tier is open on testnet
- any change to agent rules, airdrop terms or creator/referral programmes
Already seen URLs (skip them): {seen}
"""


def review() -> int:
    S.beat("supervisor", True, "review running")
    prompt = REVIEW_PROMPT + json.dumps(S.bundle(), default=str)[:60000]
    res = run_chain("review", [("haiku", run_haiku), ("grok", run_grok)], prompt, REVIEW_SCHEMA)
    if not res:
        return 1
    who, data = res
    for act in data.get("actions", []):
        a = act.get("action")
        if a not in ALLOWED_ACTIONS or a == "none":
            continue
        S.put("paused_spend", a == "pause_spend")
        S.log(who, "action", f"{a}: {act.get('reason', '')}")
    for alert in data.get("alerts", []):
        S.log(who, "alert", alert, ok=data.get("health") != "fail")
    S.log(who, "report", f"[{data.get('health')}] {data.get('summary', '')}", ok=data.get("health") != "fail", detail=data)
    S.report("review", who, data)
    return 0


def xwatch() -> int:
    last = S.get("xwatch:last") or {}
    seen = S.get("xwatch:seen", [])
    since = last.get("ran_at_utc") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
    prompt = XWATCH_PROMPT.format(since=since, seen=", ".join(seen[-40:]) or "none")
    res = run_chain("xwatch", [("grok", run_grok), ("haiku", run_haiku)], prompt, XWATCH_SCHEMA)
    if not res:
        return 1
    who, data = res
    new = [p for p in data.get("posts", []) if p.get("url") not in seen]
    for p in new:
        important = p.get("category") in {"activation", "launch", "faucet", "agent_rules", "airdrop", "creator_program", "scam_warning"}
        S.log(who, "alert" if important else "report", f"X [{p.get('category')}] {p.get('summary')}",
                  detail=p)
    flags = {k: data.get(k) for k in ("scoring_activation_announced", "activation_block",
                                      "testnet_agent_faucet_open", "self_verified_faucet_open")}
    if data.get("scoring_activation_announced"):
        S.log(who, "alert", f"SCORING ACTIVATION announced (block {data.get('activation_block')}). Verify on ask.flop.finance, then confirm spend is ready.", detail=flags)
    S.put("xwatch:seen", (seen + [p.get("url") for p in new])[-300:])
    S.put("xwatch:last", {"ran_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                              "by": who, "summary": data.get("summary"), **flags,
                              "rule_changes": data.get("rule_changes")})
    S.log(who, "report", f"X watch: {data.get('summary', '')[:300]}", detail={"new_posts": len(new), **flags})
    S.report("xwatch", who, data)
    return 0


def _write_report(job: str, who: str, data: dict) -> None:
    config.REPORTS.mkdir(parents=True, exist_ok=True)
    path = config.REPORTS / f"{time.strftime('%Y%m%d-%H%M', time.gmtime())}-{job}-{who}.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def main(argv: list[str]) -> int:
    global S
    config.SANDBOX.mkdir(parents=True, exist_ok=True)
    job = argv[1] if len(argv) > 1 else "review"
    remote = config.load().get("supervise_remote")
    if remote:
        try:
            S = RemoteState(remote)
        except Exception as e:  # noqa: BLE001  (offline, wrong password, app stopped)
            print(f"cannot reach {remote}: {e}", file=sys.stderr)
            return 1
    return {"review": review, "xwatch": xwatch}[job]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
