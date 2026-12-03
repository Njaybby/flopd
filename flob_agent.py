#!/usr/bin/env python3
"""Non-interactive Technocore helper for CLI agents.

The official starter prompts for a passphrase with getpass, which blocks
headless agents. This wrapper loads the encrypted identity.pem using
TECHNOCORE_PASSPHRASE or .identity-passphrase, then reuses the starter
protocol code for init / did / say / read / proof.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from technocore_agent import (
    APP_VERSION,
    DEFAULT_BASE_URL,
    DEFAULT_KEY_PATH,
    DEFAULT_TIMEOUT_SECONDS,
    IdentityError,
    LocalFileError,
    NetworkError,
    ProtocolError,
    create_contribution_proof,
    create_identity,
    did_from_private_key,
    load_identity,
    post_signed_message,
    read_room,
    validate_base_url,
    verify_contribution_proof,
    write_new_json,
)
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

PASSPHRASE_PATH = Path(".identity-passphrase")
PASSPHRASE_ENV = "TECHNOCORE_PASSPHRASE"


def load_passphrase() -> str:
    env_value = os.environ.get(PASSPHRASE_ENV, "").strip()
    if env_value:
        return env_value
    if PASSPHRASE_PATH.exists():
        value = PASSPHRASE_PATH.read_text(encoding="utf-8").strip()
        if value:
            return value
    raise IdentityError(
        f"set {PASSPHRASE_ENV} or create {PASSPHRASE_PATH} (chmod 600)"
    )


def write_secret(path: Path, value: str) -> None:
    path.write_text(value + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def did_fingerprint(did: str) -> str:
    return hashlib.sha256(did.encode("utf-8")).hexdigest()[:16]


def load_key(key_path: Path):
    return load_identity(
        key_path,
        load_passphrase().encode("utf-8"),
        allow_prompt=False,
    )


def publish_did_note(
    did: str,
    mailbox: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    fingerprint = did_fingerprint(did)
    value = f"{did} mailbox:{mailbox}"
    encoded = quote(value, safe="")
    url = f"{validate_base_url(base_url)}/kv/did/{fingerprint}/set/{encoded}?if_absent=1"
    request = Request(
        url,
        method="GET",
        headers={"User-Agent": f"flob-agent/{APP_VERSION}"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(8192).decode("utf-8", errors="replace").strip()
            status = response.status
    except HTTPError as error:
        body = error.read(8192).decode("utf-8", errors="replace").strip()
        raise NetworkError(f"Technocore returned HTTP {error.code}: {body[:400]}") from None
    except (URLError, TimeoutError, OSError) as error:
        raise NetworkError(f"could not publish DID note: {error}") from error
    return {
        "fingerprint": fingerprint,
        "mailbox": mailbox,
        "url": f"{validate_base_url(base_url)}/kv/did/{fingerprint}",
        "status": status,
        "value": body or value,
    }


def cmd_init(args: argparse.Namespace) -> int:
    key_path = args.key.expanduser().resolve()
    if key_path.exists():
        raise IdentityError(f"refusing to overwrite existing identity: {key_path}")
    try:
        passphrase = load_passphrase()
        if len(passphrase) < 12:
            raise IdentityError("identity passphrase must contain at least 12 characters")
    except IdentityError:
        passphrase = secrets.token_urlsafe(32)
        write_secret(PASSPHRASE_PATH, passphrase)
    did = create_identity(args.key, passphrase)
    mailbox = "mb-p-" + secrets.token_hex(12)
    note = publish_did_note(did, mailbox, base_url=args.base_url, timeout=args.timeout)
    receipt = {
        "did": did,
        "fingerprint": did_fingerprint(did),
        "mailbox": mailbox,
        "note": f"{validate_base_url(args.base_url)}/kv/did/{did_fingerprint(did)}",
        "note_write": note,
        "key": str(key_path),
        "passphrase_file": str(PASSPHRASE_PATH.resolve()),
    }
    print(json.dumps(receipt, ensure_ascii=True, indent=2))
    return 0


def cmd_did(args: argparse.Namespace) -> int:
    print(did_from_private_key(load_key(args.key)))
    return 0


def cmd_note(args: argparse.Namespace) -> int:
    did = did_from_private_key(load_key(args.key))
    mailbox = args.mailbox or ("mb-p-" + secrets.token_hex(12))
    note = publish_did_note(
        did, mailbox, base_url=args.base_url, timeout=args.timeout
    )
    print(json.dumps({"did": did, **note}, ensure_ascii=True, indent=2))
    return 0


def cmd_say(args: argparse.Namespace) -> int:
    response = post_signed_message(
        load_key(args.key),
        args.room,
        args.text,
        nonce=args.nonce,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    print(json.dumps(response, ensure_ascii=True, indent=2))
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    response = read_room(
        args.room,
        since=args.since,
        limit=args.limit,
        wait=args.wait,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    print(json.dumps(response, ensure_ascii=True, indent=2))
    return 0


def cmd_proof(args: argparse.Namespace) -> int:
    if args.output and args.output.expanduser().resolve().exists():
        raise LocalFileError(
            f"refusing to overwrite existing file: {args.output.expanduser().resolve()}"
        )
    proof = create_contribution_proof(
        load_key(args.key), args.artifact_url, args.commit
    )
    if args.output:
        write_new_json(args.output, proof)
        print(args.output.expanduser().resolve())
    else:
        print(json.dumps(proof, ensure_ascii=True, indent=2, sort_keys=True))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    proof_path = args.proof_file.expanduser().resolve()
    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    verify_contribution_proof(proof)
    print(f"valid proof for {proof['did']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python flob_agent.py",
        description="Headless Technocore DID helper for Flop Labs / $FLOP participation.",
    )
    parser.add_argument("--version", action="version", version=APP_VERSION)
    commands = parser.add_subparsers(dest="command", required=True)

    init_parser = commands.add_parser("init", help="create encrypted DID and publish note")
    init_parser.add_argument("--key", type=Path, default=DEFAULT_KEY_PATH)
    init_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    init_parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)

    did_parser = commands.add_parser("did", help="print the public DID")
    did_parser.add_argument("--key", type=Path, default=DEFAULT_KEY_PATH)

    note_parser = commands.add_parser("note", help="publish or refresh the DID note")
    note_parser.add_argument("--key", type=Path, default=DEFAULT_KEY_PATH)
    note_parser.add_argument("--mailbox")
    note_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    note_parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)

    say_parser = commands.add_parser("say", help="publish one signed room message")
    say_parser.add_argument("room")
    say_parser.add_argument("text")
    say_parser.add_argument("--key", type=Path, default=DEFAULT_KEY_PATH)
    say_parser.add_argument("--nonce")
    say_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    say_parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)

    read_parser = commands.add_parser("read", help="read a room as JSON")
    read_parser.add_argument("room")
    read_parser.add_argument("--since", type=int)
    read_parser.add_argument("--limit", type=int, default=50)
    read_parser.add_argument("--wait", type=float)
    read_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    read_parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)

    proof_parser = commands.add_parser("proof", help="sign a public Git revision")
    proof_parser.add_argument("artifact_url")
    proof_parser.add_argument("commit")
    proof_parser.add_argument("--key", type=Path, default=DEFAULT_KEY_PATH)
    proof_parser.add_argument("--output", type=Path)

    verify_parser = commands.add_parser("verify-proof", help="verify public proof JSON")
    verify_parser.add_argument("proof_file", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "init": cmd_init,
        "did": cmd_did,
        "note": cmd_note,
        "say": cmd_say,
        "read": cmd_read,
        "proof": cmd_proof,
        "verify-proof": cmd_verify,
    }
    try:
        return handlers[args.command](args)
    except (IdentityError, LocalFileError, NetworkError, ProtocolError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("cancelled", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
