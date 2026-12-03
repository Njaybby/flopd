#!/usr/bin/env python3
"""Set up the one wallet flopd uses. ./setup.sh runs this for you; run it again any time:

    python3 deploy/wallet.py           choose or replace the wallet
    python3 deploy/wallet.py --show    print the wallet address

The wallet ends up as two files, both readable only by you:
    flopd/var/agent-keystore.json   the encrypted key (a standard Polkadot JSON keystore)
    flopd/var/.keystore-pass        the password that unlocks it (random, made here)

Secrets are only ever typed into hidden prompts and handed to the FLOP CLI through environment
variables. Nothing secret is printed (except a brand-new recovery phrase, once, for you to write
down) and an existing wallet is never deleted: replacing one moves the old files aside.
"""
from __future__ import annotations

import getpass
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from flopd import config  # noqa: E402

KS, PW = config.KEYSTORE, config.KEYSTORE_PASS
FLOP = config.FLOP_BIN
SIGNER = config.PKG / "signer.mjs"

B, D, C, Y, R, G, X = "\033[1m", "\033[2m", "\033[36m", "\033[33m", "\033[31m", "\033[32m", "\033[0m"
if not sys.stdout.isatty():
    B = D = C = Y = R = G = X = ""


def node() -> str:
    return config.load().get("node_bin") or shutil.which("node") or "node"


def say(msg: str = "") -> None:
    print(msg, flush=True)


def ask(prompt: str, default: str = "") -> str:
    try:
        v = input(prompt).strip()
    except EOFError:
        v = ""
    return v or default


def yes(prompt: str, default: bool = True) -> bool:
    v = ask(f"{prompt} [{'Y/n' if default else 'y/N'}] ").lower()
    return default if not v else v.startswith("y")


def helper(args: list[str], password: str | None = None) -> dict:
    env = dict(os.environ)
    if password is not None:
        env["FLOP_KEY_PASSWORD"] = password
    r = subprocess.run([node(), str(SIGNER), *args], capture_output=True, text=True, env=env, timeout=60)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"error": (r.stderr or r.stdout or "signer did not answer").strip()[-300:]}


def flop_import(secret: str, key_type: str, out: Path, password: str) -> dict:
    env = dict(os.environ, FLOP_IMPORT_SECRET=secret, FLOP_KEY_PASSWORD=password)
    env["PATH"] = str(Path(node()).parent) + os.pathsep + env.get("PATH", "")
    r = subprocess.run([str(FLOP), "--offline", "keys", "import", "--secret-env", "FLOP_IMPORT_SECRET",
                        "--password-env", "FLOP_KEY_PASSWORD", "--type", key_type, "--name", "flopd-agent",
                        "--out", str(out), "--json"], capture_output=True, text=True, env=env, timeout=120)
    del env
    if r.returncode != 0 or not out.exists():
        msg = (r.stderr or r.stdout).strip()
        msg = msg.replace(secret, "[hidden]") if secret else msg
        return {"error": msg[-300:] or "import failed"}
    return helper(["check", str(out)], password)


def install(src_json: str, password: str) -> str:
    """Write the keystore + password into flopd/var (0600). Moves any old wallet aside first."""
    os.umask(0o077)
    config.VAR.mkdir(parents=True, exist_ok=True)
    if KS.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        KS.rename(KS.with_name(f"agent-keystore.old-{stamp}.json"))
        if PW.exists():
            PW.rename(PW.with_name(f".keystore-pass.old-{stamp}"))
        say(f"{D}Old wallet kept as flopd/var/agent-keystore.old-{stamp}.json{X}")
    KS.write_text(src_json, encoding="utf-8")
    PW.write_text(password + "\n", encoding="utf-8")
    os.chmod(KS, 0o600)
    os.chmod(PW, 0o600)
    check = helper(["check", str(KS)], password)
    if "address" not in check:
        raise SystemExit(f"{R}The saved wallet does not unlock: {check.get('error')}{X}")
    return check["address"]


def windows_path(p: str) -> str:
    """C:\\Users\\me\\Downloads\\x.json -> /mnt/c/Users/me/Downloads/x.json (WSL)."""
    p = p.strip().strip('"').strip("'")
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if m:
        return f"/mnt/{m[1].lower()}/" + m[2].replace("\\", "/")
    return os.path.expanduser(p)


# ---------------------------------------------------------------- the four ways in
def new_wallet() -> str | None:
    words = helper(["mnemonic"]).get("mnemonic")
    if not words:
        say(f"{R}Could not create a recovery phrase. Is the FLOP CLI installed? Run ./setup.sh.{X}")
        return None
    w = words.split()
    say(f"""
{B}Your new wallet's recovery phrase{X}

  Write these 12 words on paper, in order. They ARE the wallet:
  anyone who has them can take its FLOP, and without them (or a backup
  made with ./flopctl backup) a lost computer means a lost wallet.
  Never type them into a website, chat or email.
""")
    for i in range(0, 12, 3):
        say("   " + "   ".join(f"{C}{i + j + 1:>2}. {w[i + j]:<10}{X}" for j in range(3)))
    say()
    ask("Press Enter once they're written down… ")
    say("\033[2J\033[H" if sys.stdout.isatty() else "")
    for attempt in range(3):
        a, b = sorted(random.sample(range(12), 2))
        ga = ask(f"Check: what is word #{a + 1}? ").lower()
        gb = ask(f"       and word #{b + 1}? ").lower()
        if ga == w[a] and gb == w[b]:
            break
        say(f"{Y}That doesn't match.{X}")
        if attempt < 2 and yes("Show the words again?", True):
            say("   " + "  ".join(f"{i + 1}.{x}" for i, x in enumerate(w)))
            ask("Press Enter when ready… ")
            say("\033[2J\033[H" if sys.stdout.isatty() else "")
    else:
        say(f"{R}Not confirmed, so no wallet was saved. Run this again when you have paper ready.{X}")
        return None
    password = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "k.json"
        res = flop_import(words, "sr25519", out, password)
        if "address" not in res:
            say(f"{R}Import failed: {res.get('error')}{X}")
            return None
        return install(out.read_text(encoding="utf-8"), password)


def existing_file() -> str | None:
    say(f"""
{B}Use a FLOP wallet file{X}
  This is the .json keystore a FLOP wallet exports (for example from `flop keys generate`,
  the Flop Chat app's export, or polkadot.js). On Windows you can type its normal path,
  like C:\\Users\\you\\Downloads\\wallet.json.
""")
    path = Path(windows_path(ask("Path to the .json file: ")))
    if not path.is_file():
        say(f"{R}No file at {path}{X}")
        return None
    try:
        text = path.read_text(encoding="utf-8")
        meta = json.loads(text)
        assert meta.get("encoded") and meta.get("address")
    except Exception:  # noqa: BLE001
        say(f"{R}That isn't a Polkadot JSON keystore (it needs 'encoded' and 'address').{X}")
        return None
    for _ in range(3):
        pw = getpass.getpass("Its password (hidden; empty if it has none): ")
        res = helper(["check", str(path)], pw)
        if "address" in res:
            say(f"Unlocked {C}{res['address']}{X} ({res['type']}).")
            return install(text, pw)
        say(f"{Y}{res.get('error')}{X}")
    return None


def phrase_or_secret() -> str | None:
    say(f"""
{B}Import a recovery phrase or secret key{X}
  Paste your 12 or 24 words, or a raw secret (0x + 64 hex characters). The input is hidden.
  Tip: give your wallet's address too, so we can confirm it's the same wallet.
""")
    secret = getpass.getpass("Words or secret (hidden): ").strip()
    secret = " ".join(secret.split()) if " " in secret else secret
    if not secret:
        return None
    expected = ask("Your wallet address (optional, Enter to skip): ")
    password = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as tmp:
        found = {}
        for kt in ("sr25519", "ed25519"):
            out = Path(tmp) / f"{kt}.json"
            res = flop_import(secret, kt, out, password)
            if "address" in res:
                found[kt] = (res["address"], out)
        secret = ""
        if not found:
            say(f"{R}The FLOP CLI couldn't read that phrase or secret.{X}")
            return None
        if expected:
            match = [kt for kt, (addr, _) in found.items() if addr == expected]
            if not match:
                say(f"{R}Neither key type gives {expected}.{X} We got: " +
                    ", ".join(f"{a} ({k})" for k, (a, _) in found.items()))
                return None
            kt = match[0]
        else:
            kt = "sr25519" if "sr25519" in found else "ed25519"
            say(f"This phrase gives {C}{found[kt][0]}{X} as {kt} (what most wallets use).")
            other = "ed25519" if kt == "sr25519" else "sr25519"
            if other in found and not yes("Is that your address?", True):
                kt = other
                say(f"Using {C}{found[kt][0]}{X} ({kt}) instead.")
        return install(found[kt][1].read_text(encoding="utf-8"), password)


def technocore() -> str | None:
    say(f"""
{B}Use a Technocore identity.pem{X}
  The DID key from the Technocore starter. Your wallet address will be that DID's address.
""")
    try:
        from technocore_agent import load_identity  # noqa: WPS433  (needs python3-cryptography)
    except ImportError:
        say(f"{R}This option needs Python's cryptography package:{X} sudo apt install python3-cryptography")
        return None
    path = Path(windows_path(ask("Path to identity.pem: ", str(ROOT / "identity.pem"))))
    if not path.is_file():
        say(f"{R}No file at {path}{X}")
        return None
    pw = os.environ.get("TECHNOCORE_PASSPHRASE") or ""
    if not pw and (ROOT / ".identity-passphrase").exists() and path.resolve() == (ROOT / "identity.pem").resolve():
        pw = (ROOT / ".identity-passphrase").read_text(encoding="utf-8").strip()
    if not pw:
        pw = getpass.getpass("Its passphrase (hidden): ")
    try:
        key = load_identity(path, pw.encode(), allow_prompt=False)
    except Exception as e:  # noqa: BLE001
        say(f"{R}Could not unlock it: {e}{X}")
        return None
    seed = "0x" + key.private_bytes_raw().hex()
    password = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "k.json"
        res = flop_import(seed, "ed25519", out, password)
        seed = ""
        if "address" not in res:
            say(f"{R}Import failed: {res.get('error')}{X}")
            return None
        if path.resolve() != (ROOT / "identity.pem").resolve() and not (ROOT / "identity.pem").exists():
            shutil.copy2(path, ROOT / "identity.pem")
            os.chmod(ROOT / "identity.pem", 0o600)
        return install(out.read_text(encoding="utf-8"), password)


def current() -> str | None:
    if not KS.exists():
        return None
    try:
        return json.loads(KS.read_text(encoding="utf-8")).get("address")
    except (OSError, json.JSONDecodeError):
        return None


def main() -> int:
    if "--show" in sys.argv:
        addr = current()
        say(addr or "No wallet yet. Run ./setup.sh")
        return 0 if addr else 1
    if not FLOP.exists():
        say(f"{R}The FLOP CLI isn't installed yet. Run ./setup.sh first.{X}")
        return 1
    addr = current()
    if addr:
        ok = PW.exists() and "address" in helper(["check", str(KS)], PW.read_text().strip())
        say(f"\nflopd already has a wallet: {C}{addr}{X}" + ("" if ok else f" {R}(but it does not unlock!){X}"))
        if ok and yes("Keep using it?", True):
            return 0
        if not yes(f"{Y}Replace it? The old files are kept in flopd/var, not deleted.{X}", False):
            return 0 if ok else 1
    say(f"""
{B}Which wallet should flopd use?{X}

  1) Create a brand-new wallet            {D}(easiest; you'll write down 12 words){X}
  2) I have a FLOP wallet file (.json)    {D}(a keystore + its password){X}
  3) I have a recovery phrase or secret   {D}(12/24 words, or 0x… secret key){X}
  4) I have a Technocore identity.pem     {D}(the DID starter's key){X}
""")
    choice = ask("Choose 1-4 [1]: ", "1")
    fn = {"1": new_wallet, "2": existing_file, "3": phrase_or_secret, "4": technocore}.get(choice)
    if not fn:
        say("Nothing changed.")
        return 1
    addr = fn()
    if not addr:
        say("No wallet was saved.")
        return 1
    say(f"""
{G}Wallet ready.{X}  Address: {C}{addr}{X}

  Back it up now:  ./flopctl backup   (copies the wallet file + password to a folder you choose)
""")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("\nCancelled. Nothing changed.")
        sys.exit(130)
