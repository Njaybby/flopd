"""Local dashboard: http://127.0.0.1:8787  (bound to localhost only)."""

from __future__ import annotations

import base64
import hmac
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import chain, config, store

UNITS = ["flopd-worker.service", "flopd-dashboard.service", "flopd-review.timer", "flopd-xwatch.timer"]
INDEX = Path(__file__).resolve().parent / "static" / "index.html"
MARK = Path(__file__).resolve().parent / "static" / "mark.png"
PASSWORD = os.environ.get("FLOPD_DASHBOARD_PASSWORD", "")


def systemctl(*args: str) -> str:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"


def unit_states() -> dict:
    out = {}
    for u in UNITS:
        props = systemctl("show", u, "--property=ActiveState,SubState,ActiveEnterTimestamp,NextElapseUSecRealtime,NRestarts")
        d = dict(line.split("=", 1) for line in props.splitlines() if "=" in line)
        out[u] = d
    try:  # timers here are monotonic, so NextElapseUSecRealtime is empty; list-timers has the real time
        for t in json.loads(systemctl("list-timers", "--all", "--output=json", "--no-pager") or "[]"):
            if t.get("unit") in out and t.get("next"):
                out[t["unit"]]["next_ts"] = t["next"] / 1e6
    except (ValueError, TypeError):
        pass
    return out


ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{40,60}$")
_cache: dict = {}


def refresh_external() -> None:
    """Public lookups the page shows, cached so a page load never waits on the network."""
    addr = (store.get("net:testnet") or {}).get("address")
    if addr and ADDRESS_RE.match(addr) and time.time() - _cache.get("vouchers_ts", 0) > 120:
        code, body = chain.http_json(f"https://testnet.flopscan.io/api/accounts/{addr}/vouchers", timeout=20)
        if code == 200 and isinstance(body, dict):
            _cache["vouchers"] = {"total": sum(int(s.get("totalUnits") or 0) for s in body.get("streams", [])) / 1e18,
                                  "mints": sum(int(s.get("mints") or 0) for s in body.get("streams", [])),
                                  "finalized": body.get("finalizedBlock"),
                                  "recent": [{"ts": r.get("timestamp", 0) / 1000, "units": int(r.get("units") or 0) / 1e18,
                                              "block": r.get("blockNumber"), "source": r.get("source")}
                                             for r in body.get("recent", [])],
                                  "checked": time.time()}
            _cache["vouchers_ts"] = time.time()
    code, body = chain.http_json(f"{config.FAUCET}/limits", timeout=20)
    if code == 200 and isinstance(body, dict):
        f = body.get("faucet") or {}
        refill = ((f.get("agent") or {}).get("pools") or {}).get("refill") or {}
        _cache["faucet"] = {"status": f.get("status"), "pending": f.get("pendingGrants"),
                            "refill_remaining": refill.get("remainingFlop"), "refill_limit": refill.get("limitFlop"),
                            "signing_held": body.get("signingHeld"), "as_of": body.get("asOf"), "checked": time.time()}


def background() -> None:
    while True:
        store.beat("dashboard", True, "serving")
        try:
            refresh_external()
        except Exception:  # noqa: BLE001  (best effort; the page shows the last good value)
            pass
        time.sleep(60)


SESSION_RE = re.compile(r"on (\S+) \(([^)]*)\) in (\d+)s, escrow ([\d.]+)")


def sessions(limit: int = 40) -> list[dict]:
    """Spend attempts that got as far as a miner: settled, failed or timed out."""
    out = []
    with store.connect() as c:
        rows = c.execute("SELECT ts, ok, summary, detail FROM events WHERE kind='spend' AND source='worker' "
                         "ORDER BY id DESC LIMIT 200").fetchall()
    for r in rows:
        summary = r["summary"] or ""
        if summary.startswith(("Miner relay", "No relayed miner", "Network fees", "Skipped")):
            continue  # nothing was opened
        try:
            detail = json.loads(r["detail"]) if r["detail"] else {}
        except ValueError:
            detail = {}
        detail = detail if isinstance(detail, dict) else {}
        m = SESSION_RE.search(summary)
        route = str(detail.get("route") or "")
        miner = (re.search(r"'miner': '([^']+)'", route) or [None, None])[1]
        model = (re.search(r"'model': '([^']+)'", route) or [None, None])[1]
        reply = ((detail.get("result") or {}).get("reply") if isinstance(detail.get("result"), dict) else None) or ""
        reason = detail.get("reason")
        if not r["ok"] and not reason:  # sessions logged before reasons were recorded
            from flopd.worker import failure_reason
            reason = failure_reason(str(detail.get("stderr") or summary))
        out.append({"ts": r["ts"], "ok": bool(r["ok"]), "summary": summary,
                    "reason": reason, "cost": detail.get("cost"), "fees": detail.get("fees"),
                    "fee_multiplier": detail.get("fee_multiplier"),
                    "miner": miner or (m and m[1]), "model": model or (m and m[2]),
                    "seconds": int(m[3]) if m else None, "escrow": float(m[4]) if m else None,
                    "prompt": detail.get("prompt"), "reply": reply.strip()[:600]})
        if len(out) >= limit:
            break
    return out


def totals() -> dict:
    t: dict = {}
    with store.connect() as c:
        for kind in ("claim", "spend"):
            for net in config.NETWORKS:
                row = c.execute("SELECT SUM(ok) ok, COUNT(*) n FROM events WHERE kind=? AND network=? AND source='worker'",
                                (kind, net)).fetchone()
                t[f"{kind}_{net}"] = {"ok": row["ok"] or 0, "total": row["n"] or 0}
        first = c.execute("SELECT MIN(ts) FROM events").fetchone()[0]
    t["since"] = first
    return t


def pause_info() -> dict | None:
    """Who last paused or resumed spending, and why."""
    with store.connect() as c:
        row = c.execute("SELECT ts, source, summary FROM events WHERE kind='action' AND "
                        "(summary LIKE 'pause_spend%' OR summary LIKE 'resume_spend%' OR summary LIKE 'Spending %') "
                        "ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    text = row["summary"]
    reason = text.split(":", 1)[1].strip() if text.startswith(("pause_spend", "resume_spend")) else text
    return {"ts": row["ts"], "by": row["source"], "reason": reason}


def fees(cfg: dict) -> dict:
    """Latest chain fee multiplier: from the spend check or the probe, whichever is newer."""
    from flopd.worker import FEE_PER_SESSION_AT_1X, fee_limit
    gate = store.get("fees:testnet") or {}
    net = store.get("net:testnet") or {}
    if net.get("fee_multiplier") is not None and (net.get("checked") or 0) > (gate.get("checked") or 0):
        gate = {"multiplier": net["fee_multiplier"], "checked": net["checked"]}
    mult, limit = gate.get("multiplier"), fee_limit(cfg)
    return {"multiplier": mult, "checked": gate.get("checked"), "limit": limit,
            "high": bool(mult is not None and limit and mult > limit),
            "est_session_fees": round(mult * FEE_PER_SESSION_AT_1X, 3) if mult is not None else None}


def state() -> dict:
    cfg = config.load()
    reports = sorted(config.REPORTS.glob("*-review-*.json"))[-1:] if config.REPORTS.exists() else []
    return {
        "now": time.time(),
        "identity": store.get("identity"),
        "target_network": store.get("target_network"),
        "status": store.get("status"),
        "networks": {n: store.get(f"net:{n}") for n in config.NETWORKS},
        "docs": {k: store.get(f"doc:{k}") for k in ("faq_counting", "faq_self", "faq_now", "testnet_status")},
        "xwatch": store.get("xwatch:last"),
        "market": {n: store.get(f"market:{n}") for n in config.NETWORKS},
        "heartbeats": (store.beat("dashboard", True, "serving"), store.heartbeats())[1],
        "units": unit_states(),
        "totals": totals(),
        "spend_paused": bool(store.get("paused_spend")),
        "alerts_seen_ts": store.get("alerts_seen_ts") or 0,
        "config": {"mode": cfg["mode"], "spend_enabled": cfg["spend_enabled"],
                   "spend_command_set": bool(cfg["spend_miner"] and cfg["spend_endpoint"]
                                             and config.KEYSTORE.exists() and config.KEYSTORE_PASS.exists()),
                   "keystore": config.KEYSTORE.exists(),
                   "spend_session_flop": cfg["spend_session_flop"],
                   "spend_sessions_per_day": cfg["spend_sessions_per_day"]},
        "events": store.recent(250),
        "sessions": sessions(),
        "hist": {n: store.get(f"hist:{n}") or [] for n in config.NETWORKS},
        "vouchers": _cache.get("vouchers"),
        "faucet": _cache.get("faucet"),
        "relay": store.get("relay:last"),  # recorded by the worker; the directory is rate-limited
        "claim": {"busy_count": store.get("claim:busy_count") or 0, "next": store.get("next:claim"),
                  "pending": bool(store.get("claim:pending"))},
        "next_spend": store.get("next:spend"),
        "fees": fees(cfg),
        "fee_wait": bool(store.get("spend:fee_wait:testnet")),
        "pause_info": pause_info(),
        "activity": store.get("activity"),
        "spent_today": store.get(f"spent:testnet:{time.strftime('%Y-%m-%d', time.gmtime())}") or 0,
        "explorer": "https://testnet.flopscan.io",
        "update": store.get("update:status"),
        "ai_reviewers": any(b["component"] in ("haiku", "grok") for b in store.heartbeats())
                        or (Path.home() / ".config/systemd/user/flopd-review.timer").exists()
                        and unit_states().get("flopd-review.timer", {}).get("ActiveState") == "active",
        "latest_report": ({**json.loads(reports[0].read_text()), "_file": reports[0].name,
                           "_ts": reports[0].stat().st_mtime} if reports else None),
    }


# What a remote supervisor (flopd.supervisor with "supervise_remote") may read and write.
SUP_KEYS = {"paused_spend", "xwatch:seen", "xwatch:last"}
SUP_SOURCES = {"haiku", "grok", "supervisor"}
SUP_KINDS = {"alert", "report", "action", "error"}


def supervisor_context() -> dict:
    from . import supervisor  # noqa: WPS433
    return {"bundle": supervisor.bundle(), "kv": {k: store.get(k) for k in SUP_KEYS}}


def supervisor_ops(ops) -> int:
    """Apply results sent by a remote supervisor. Everything outside the allowlist is refused."""
    if not isinstance(ops, list) or len(ops) > 50:
        raise ValueError("ops must be a list of at most 50")
    for op in ops:
        kind = op.get("op")
        if kind == "put" and op.get("key") in SUP_KEYS:
            value = op.get("value")
            if op["key"] == "paused_spend":
                value = bool(value)
            store.put(op["key"], value)
        elif kind == "beat" and op.get("component") in SUP_SOURCES | {"xwatch"}:
            store.beat(op["component"], bool(op.get("ok", True)), str(op.get("note", ""))[:300])
        elif kind == "log" and op.get("source") in SUP_SOURCES and op.get("kind") in SUP_KINDS:
            store.log(op["source"], op["kind"], str(op.get("summary", ""))[:2000], ok=bool(op.get("ok", True)),
                      detail=op.get("detail"))
        elif kind == "report" and op.get("job") in ("review", "xwatch") and op.get("who") in ("haiku", "grok") \
                and isinstance(op.get("data"), dict):
            config.REPORTS.mkdir(parents=True, exist_ok=True)
            path = config.REPORTS / f"{time.strftime('%Y%m%d-%H%M', time.gmtime())}-{op['job']}-{op['who']}.json"
            path.write_text(json.dumps(op["data"], indent=2), encoding="utf-8")
        else:
            raise ValueError(f"op not allowed: {str(op)[:120]}")
    return len(ops)


ACTIONS = {
    "restart-worker": lambda: systemctl("restart", "flopd-worker.service"),
    "run-review": lambda: systemctl("start", "--no-block", "flopd-review.service"),
    "run-xwatch": lambda: systemctl("start", "--no-block", "flopd-xwatch.service"),
    "probe-now": lambda: (store.put("next:probe", 0), store.put("next:market", 0)),
    "pause-spend": lambda: store.put("paused_spend", True),
    "resume-spend": lambda: store.put("paused_spend", False),
    "update-now": lambda: store.put("next:update", 0),
    "ack-alerts": lambda: store.put("alerts_seen_ts", time.time()),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        """Password gate, used when the dashboard listens beyond localhost (e.g. on Fly.io)."""
        if not PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        try:
            given = base64.b64decode(header[6:]).decode().split(":", 1)[1] if header.startswith("Basic ") else ""
        except (ValueError, IndexError):
            given = ""
        if hmac.compare_digest(given.encode(), PASSWORD.encode()):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="flopd", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):  # noqa: N802
        if not self._authorized():
            return
        if self.path in ("/", "/index.html"):
            self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/mark.png":
            self._send(200, MARK.read_bytes(), "image/png")
        elif self.path == "/api/supervisor/context":
            if self.headers.get("X-Flopd") != "1":
                self._send(403, b"forbidden", "text/plain")
                return
            self._send(200, json.dumps(supervisor_context(), default=str).encode(), "application/json")
        elif self.path == "/api/state":
            self._send(200, json.dumps(state(), default=str).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        if not self._authorized():
            return
        if self.path == "/api/supervisor/ops" and self.headers.get("X-Flopd") == "1":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 1_000_000:
                    raise ValueError("too large")
                applied = supervisor_ops(json.loads(self.rfile.read(n) or b"[]"))
                self._send(200, json.dumps({"ok": True, "applied": applied}).encode(), "application/json")
            except (ValueError, json.JSONDecodeError) as e:
                self._send(400, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")
            return
        # Custom header blocks cross-site form posts from other pages.
        if self.headers.get("X-Flopd") != "1" or not self.path.startswith("/api/action/"):
            self._send(403, b"forbidden", "text/plain")
            return
        name = self.path.rsplit("/", 1)[-1]
        if name.startswith("mode-") and name[5:] in ("auto", "devnet", "testnet"):
            cfg = config.load()
            cfg["mode"] = name[5:]
            config.save(cfg)
            result = f"mode={name[5:]}"
        elif name in ACTIONS:
            result = ACTIONS[name]() or "ok"
        else:
            self._send(400, b"unknown action", "text/plain")
            return
        store.log("dashboard", "action", f"{name} clicked")
        self._send(200, json.dumps({"ok": True, "result": str(result)}).encode(), "application/json")


def main() -> None:
    port = int(os.environ.get("PORT") or config.load()["dashboard_port"])
    host = os.environ.get("FLOPD_DASHBOARD_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1") and not PASSWORD:
        raise SystemExit("Refusing to serve the dashboard beyond localhost without FLOPD_DASHBOARD_PASSWORD.")
    store.beat("dashboard", True, f"listening {host}:{port}")
    threading.Thread(target=background, daemon=True).start()
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
