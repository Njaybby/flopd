"""Read-only chain and service helpers using only the standard library."""

from __future__ import annotations

import hashlib
import json
import re
import html
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

UA = "flopd/0.1"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# twox128("System") ++ twox128("Account"), the standard Substrate prefix.
SYSTEM_ACCOUNT_PREFIX = bytes.fromhex(
    "26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9"
)


class Busy(RuntimeError):
    """The endpoint is rate limiting; back off and try later."""


def http(url: str, *, data: dict | None = None, timeout: float = 20) -> tuple[int, str]:
    body = json.dumps(data).encode() if data is not None else None
    req = Request(url, data=body, method="POST" if body else "GET", headers={
        "User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json, text/plain, */*",
    })
    try:
        with urlopen(req, timeout=timeout) as r:
            return r.status, r.read(400_000).decode("utf-8", "replace")
    except HTTPError as e:
        return e.code, e.read(20_000).decode("utf-8", "replace")
    except (URLError, TimeoutError, OSError) as e:
        return 0, f"network error: {e}"


def http_json(url: str, **kw):
    status, text = http(url, **kw)
    try:
        return status, json.loads(text)
    except json.JSONDecodeError:
        return status, {"raw": text[:500]}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def faucet_call(url: str, *, data: dict | None = None, receipt: str | None = None, timeout: float = 45):
    """POST a claim, or read a claim's status with its receipt. Returns (status, json dict).

    Never follows a redirect, so the receipt can't leak to another host. A Retry-After header is
    copied into "retryAfterSeconds" when the body doesn't carry one.
    """
    headers = {"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"}
    if receipt:
        headers["Authorization"] = f"Bearer {receipt}"
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  method="POST" if data is not None else "GET", headers=headers)
    try:
        try:
            with build_opener(_NoRedirect).open(req, timeout=timeout) as r:
                code, text, retry = r.status, r.read(20_000), r.headers.get("Retry-After")
        except HTTPError as e:
            code, text, retry = e.code, e.read(20_000), e.headers.get("Retry-After")
    except (URLError, TimeoutError, OSError) as e:
        return 0, {"error": f"network error: {e}"}
    text = text.decode("utf-8", "replace")
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        body = None
    if not isinstance(body, dict):
        body = {"error": "unreadable answer from the faucet", "raw": text[:200]}
    if not body.get("retryAfterSeconds") and (retry or "").isdigit():
        body["retryAfterSeconds"] = int(retry)
    return code, body


def rpc(endpoint: str, method: str, params: list | None = None):
    status, text = http(endpoint, data={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []})
    if status in (429, 503) or "Too many connections" in text:
        raise Busy(text[:120])
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError(f"{method}: HTTP {status}: {text[:160]}") from None
    if "error" in payload:
        raise RuntimeError(f"{method}: {payload['error']}")
    return payload["result"]


def ss58_encode(pubkey: bytes, prefix: int = 42) -> str:
    if prefix < 64:
        pre = bytes([prefix])
    else:  # two-byte form
        pre = bytes([((prefix & 0xFC) >> 2) | 0x40, (prefix >> 8) | ((prefix & 0x03) << 6)])
    raw = pre + pubkey
    check = hashlib.blake2b(b"SS58PRE" + raw, digest_size=64).digest()[:2]
    data = raw + check
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    pad = len(data) - len(data.lstrip(b"\0"))
    return "1" * pad + out


def ss58_decode(address: str) -> bytes:
    """32-byte public key from an SS58 address (checksum verified)."""
    n = 0
    for ch in address:
        n = n * 58 + B58.index(ch)
    data = n.to_bytes((n.bit_length() + 7) // 8, "big")
    data = b"\0" * (len(address) - len(address.lstrip("1"))) + data
    pre_len = 1 if data[0] < 64 else 2
    raw, check = data[:-2], data[-2:]
    if hashlib.blake2b(b"SS58PRE" + raw, digest_size=64).digest()[:2] != check or len(raw) - pre_len != 32:
        raise ValueError(f"not a valid SS58 address: {address}")
    return raw[pre_len:]


def account_storage_key(pubkey: bytes) -> str:
    return "0x" + (SYSTEM_ACCOUNT_PREFIX + hashlib.blake2b(pubkey, digest_size=16).digest() + pubkey).hex()


def free_balance(endpoint: str, pubkey: bytes, decimals: int = 18) -> float | None:
    """Free balance in whole FLOP, or 0.0 when the account does not exist."""
    raw = rpc(endpoint, "state_getStorage", [account_storage_key(pubkey)])
    if not raw:
        return 0.0
    b = bytes.fromhex(raw[2:])
    # AccountInfo: nonce, consumers, providers, sufficients (u32 each) then free u128
    free = int.from_bytes(b[16:32], "little")
    return free / 10**decimals


# twox128("TransactionPayment") + twox128("NextFeeMultiplier"): the same key on every Substrate chain.
FEE_MULTIPLIER_KEY = "0x3f1467a096bcd71a5b6a0c8155e208103f2edf3bdf381debe331ab7446addfdc"


def fee_multiplier(endpoint: str) -> float | None:
    """The chain's transaction-fee multiplier (1.0 = normal). It climbs when blocks are full."""
    raw = rpc(endpoint, "state_getStorage", [FEE_MULTIPLIER_KEY])
    if not raw:
        return None
    return int.from_bytes(bytes.fromhex(raw[2:]), "little") / 1e18


def page_text(url: str) -> str:
    status, raw = http(url, timeout=30)
    if status != 200:
        raise RuntimeError(f"{url}: HTTP {status}")
    t = re.sub(r"(?s)<(script|style).*?</\1>", " ", raw)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def faq_answer(text: str, question: str) -> str:
    """Return the FAQ answer under a question heading (up to the next '?')."""
    i = text.find(question)
    if i < 0:
        return ""
    rest = text[i + len(question):]
    m = re.search(r"[A-Z][^.?!]{3,120}\?", rest[40:])
    end = 40 + m.start() if m else 1200
    return rest[:end].strip()
