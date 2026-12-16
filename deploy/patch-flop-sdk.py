#!/usr/bin/env python3
"""Patch @flop-labs/sdk direct sessions so offer opens work through the Flop Chat miner relay.

Problem (SDK 0.14.1-0.17.2, CLI 0.10.8-0.12.2): after an offer open, `runDirectSession` waits for the miner to
move the channel from PendingAck to Open *before* it POSTs /session/open. Relayed miners only
spin up a host (and acknowledge) after /session/open, so both sides wait forever, and the offer
path sets no ack deadline, so the CLI never gives up.

Fix: the same order the official chat.flop.network app uses: notify the miner (/session/info for
the auth challenge, then /session/open, which already retries "channel not found on-chain") right
after the open lands. Also stop waiting for an offer ack after 10 minutes and fail with the channel
id instead of hanging, so the worker can move on.

Idempotent. Re-run after `npm install` in tools/flop-cli.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "tools/flop-cli/node_modules/@flop-labs/sdk/dist/compute-channel/direct-session.js"
MARK = "/* flopd-patch: early-notify */"

EDITS = [
    (
        "        channelId = opened.channelId;\n        expectedEnclave = signed.offer.enclaveKey;\n    }",
        "        channelId = opened.channelId;\n        expectedEnclave = signed.offer.enclaveKey;\n"
        f"        {MARK}\n"
        "        offerAckWaitUntil = Date.now() + 10 * 60_000;\n"
        "        try {\n"
        "            await rt.info(channelId, key);\n"
        "            await rt.open(channelId, key);\n"
        "            earlyOpened = true;\n"
        "        }\n"
        "        catch (error) {\n"
        "            earlyOpenError = error;\n"
        "        }\n"
        "    }",
    ),
    (
        "    let channelId;\n    let expectedEnclave;\n    let ackDeadline;\n",
        "    let channelId;\n    let expectedEnclave;\n    let ackDeadline;\n"
        "    let offerAckWaitUntil;\n    let earlyOpened = false;\n    let earlyOpenError;\n",
    ),
    (
        "            if (ackDeadline !== undefined && block > ackDeadline) {\n"
        "                ackTimedOut = true;\n"
        "                throw new Error(\"miner acknowledgement timed out\");\n"
        "            }\n"
        "            await rt.pause();",
        "            if (ackDeadline !== undefined && block > ackDeadline) {\n"
        "                ackTimedOut = true;\n"
        "                throw new Error(\"miner acknowledgement timed out\");\n"
        "            }\n"
        "            if (offerAckWaitUntil !== undefined && Date.now() > offerAckWaitUntil) {\n"
        "                ackTimedOut = true;\n"
        "                throw new Error(`miner did not acknowledge the offer open within 10 min${earlyOpenError ? ` (early /session/open failed: ${String(earlyOpenError?.message ?? earlyOpenError).slice(0, 200)})` : \"\"}`);\n"
        "            }\n"
        "            await rt.pause();",
    ),
    (
        "        await rt.open(channelId, key);\n        const receipt",
        "        if (!earlyOpened)\n            await rt.open(channelId, key);\n        const receipt",
    ),
    (
        "        originalFailure ??= cause;\n",
        "        originalFailure ??= cause;\n"
        "        if (ackTimedOut && offerAckWaitUntil !== undefined) {\n"
        "            recovery = { stage: \"inspect_finalized\", code: \"OFFER_PENDING_ACK\", outcome: \"unknown\" };\n"
        "            throw failed(\"offer channel still PendingAck; escrow stays locked until the miner acks or the channel times out\", cause);\n"
        "        }\n",
    ),
]


TRANSPORT = TARGET.with_name("transport-http.js")
SIGN_MARK = "/* flopd-patch: sign-session-path */"
# Through a relay the URL path is /api/miner-session/<miner>/session/x, but the miner verifies the
# signature over /session/x (what chat.flop.network signs). Sign only the /session/... suffix.
SIGN_PATH = SIGN_MARK + ' ((p) => p.slice(Math.max(p.lastIndexOf("/session/"), 0)))(new URL(url).pathname)'
SIGN_EDITS = [
    # SDK 0.17.x
    ("    const path = new URL(url).pathname;\n    const authorization = ",
     f"    const path = {SIGN_PATH};\n    const authorization = "),
    # SDK 0.14.1-0.16.0
    ('...requestHeaders?.("POST", new URL(url).pathname, encoded) },',
     f'...requestHeaders?.("POST", {SIGN_PATH}, encoded) }},'),
]


def patch_transport() -> int:
    text = TRANSPORT.read_text(encoding="utf-8")
    if SIGN_MARK in text:
        print("transport already patched")
        return 0
    hits = [(old, new) for old, new in SIGN_EDITS if text.count(old) == 1]
    if len(hits) != 1:
        print("transport anchor not found exactly once (SDK changed?)", file=sys.stderr)
        return 2
    TRANSPORT.with_suffix(".js.orig").write_text(text, encoding="utf-8")
    TRANSPORT.write_text(text.replace(*hits[0]), encoding="utf-8")
    print("patched", TRANSPORT)
    return 0


def main() -> int:
    rc = patch_transport() if TRANSPORT.exists() else 1
    if rc:
        return rc
    if not TARGET.exists():
        print(f"missing {TARGET}", file=sys.stderr)
        return 1
    text = TARGET.read_text(encoding="utf-8")
    if MARK in text:
        print("already patched")
        return 0
    for old, new in EDITS:
        if text.count(old) != 1:
            print(f"anchor not found exactly once (SDK changed?):\n{old[:120]}", file=sys.stderr)
            return 2
        text = text.replace(old, new)
    TARGET.with_suffix(".js.orig").write_text(TARGET.read_text(encoding="utf-8"), encoding="utf-8")
    TARGET.write_text(text, encoding="utf-8")
    print("patched", TARGET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
