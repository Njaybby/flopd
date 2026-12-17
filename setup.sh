#!/usr/bin/env bash
# flopd one-time setup. Run it from the folder you cloned:   ./setup.sh
# Safe to run again: it skips what's already done and never deletes a wallet.
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"

if [ -t 1 ]; then B=$'\e[1m'; C=$'\e[36m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; D=$'\e[2m'; X=$'\e[0m'; else B= C= G= Y= R= D= X=; fi
step() { printf '\n%s==> %s%s\n' "$C$B" "$*" "$X"; }
ok()   { printf '   %s✓%s %s\n' "$G" "$X" "$*"; }
warn() { printf '   %s!%s %s\n' "$Y" "$X" "$*"; }
die()  { printf '\n%s✗ %s%s\n\n' "$R" "$*" "$X"; exit 1; }
yes()  { local a; read -r -p "   $1 [Y/n] " a || true; [[ -z "$a" || "$a" =~ ^[Yy] ]]; }

printf '%s\n' "${B}flopd setup${X} ${D}(FLOP testnet agent: claims the faucet, buys inference, earns Agent vouchers)${X}"

# ------------------------------------------------------------------ 1. the computer
step "Checking this computer"
[ "$(uname -s)" = "Linux" ] || die "flopd runs on Linux or on Windows through WSL (see README, step 1)."
is_wsl=0; grep -qi microsoft /proc/version 2>/dev/null && is_wsl=1
[ "$is_wsl" = 1 ] && ok "Windows + WSL" || ok "Linux"

if ! systemctl --user show-environment >/dev/null 2>&1; then
  if [ "$is_wsl" = 1 ]; then
    die "systemd is off in WSL. Fix it once:
     1. In this Ubuntu window run:   sudo sh -c 'printf \"[boot]\\nsystemd=true\\n\" >> /etc/wsl.conf'
     2. In Windows PowerShell run:   wsl --shutdown
     3. Open Ubuntu again and run ./setup.sh again."
  fi
  die "systemd user services are not available on this system (flopd needs them to keep running)."
fi
ok "systemd is on"

missing=()
command -v git >/dev/null || missing+=(git)
command -v curl >/dev/null || missing+=(curl)
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null || missing+=(python3)
if [ ${#missing[@]} -gt 0 ]; then
  warn "Missing: ${missing[*]}"
  if yes "Install them now with apt (asks for your Ubuntu password)?"; then
    sudo apt-get update -y && sudo apt-get install -y "${missing[@]}"
  else
    die "Install them with:  sudo apt install ${missing[*]}   then run ./setup.sh again."
  fi
fi
ok "git, curl, python $(python3 -c 'import platform; print(platform.python_version())')"

# ------------------------------------------------------------------ 2. Node 22+
step "Checking Node.js (the FLOP CLI needs version 22 or newer)"
node_major() { "$1" -e 'process.stdout.write(process.versions.node.split(".")[0])' 2>/dev/null || echo 0; }
export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh" >/dev/null 2>&1 || true
NODE="$(command -v node || true)"
if [ -z "$NODE" ] || [ "$(node_major "$NODE")" -lt 22 ]; then
  [ -n "$NODE" ] && warn "Found Node $("$NODE" --version), which is too old."
  if [ -s "$NVM_DIR/nvm.sh" ] && nvm ls 22 >/dev/null 2>&1; then
    nvm use 22 >/dev/null
  elif yes "Install Node 22 for your user with nvm (no admin rights needed)?"; then
    if [ ! -s "$NVM_DIR/nvm.sh" ]; then
      curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash >/dev/null
      . "$NVM_DIR/nvm.sh"
    fi
    nvm install 22 >/dev/null && nvm use 22 >/dev/null
  else
    die "Install Node 22 or newer, then run ./setup.sh again."
  fi
  NODE="$(command -v node)"
fi
[ "$(node_major "$NODE")" -ge 22 ] || die "Node 22+ still not found."
ok "Node $("$NODE" --version) at $NODE"
export PATH="$(dirname "$NODE"):$PATH"

# ------------------------------------------------------------------ 3. FLOP CLI
step "Installing the FLOP CLI (pinned version, one-time ~250 MB)"
if [ -x tools/flop-cli/node_modules/.bin/flop ] && [ tools/flop-cli/node_modules/.package-lock.json -nt tools/flop-cli/package-lock.json ]; then
  ok "already installed"
else
  (cd tools/flop-cli && npm ci --no-audit --no-fund --loglevel=error) || die "npm could not install the FLOP CLI (check your internet connection and run ./setup.sh again)."
  ok "installed"
fi
python3 deploy/patch-flop-sdk.py >/dev/null && ok "relay fix applied to the SDK" || die "The SDK fix did not apply. Please report this (see README: Getting help)."
ok "FLOP CLI $(tools/flop-cli/node_modules/.bin/flop --version)"

mkdir -p flopd/var && chmod 700 flopd/var
python3 - "$NODE" <<'PY'
import sys
from flopd import config
cfg = config.load(); cfg["node_bin"] = sys.argv[1]; config.save(cfg)
PY

# ------------------------------------------------------------------ 4. wallet
step "Wallet"
python3 deploy/wallet.py || [ -f flopd/var/agent-keystore.json ] || die "flopd needs a wallet. Run ./setup.sh again when you're ready."
ADDR="$(python3 deploy/wallet.py --show)"
ok "Wallet: $ADDR"

# ------------------------------------------------------------------ 5. spending
step "Spending"
cat <<EOF
   flopd earns by paying miners for small AI answers (about 0.1 testnet FLOP each, up to
   24 a day). Testnet FLOP is free from the faucet and has no market value; it keeps 0.5 FLOP
   back and never spends more than the wallet holds. Without spending, nothing is earned.
EOF
spend=false; yes "Turn automatic spending on?" && spend=true
python3 - "$spend" <<'PY'
import sys
from flopd import config
cfg = config.load(); cfg["spend_enabled"] = sys.argv[1] == "true"; config.save(cfg)
PY
[ "$spend" = true ] && ok "Spending on" || warn "Spending off (turn it on later: ./flopctl spend on)"

# ------------------------------------------------------------------ 6. services
step "Starting flopd in the background"
bash deploy/install.sh >/dev/null || die "Could not install the services."
sleep 3
systemctl --user is-active --quiet flopd-worker.service && ok "worker running" || warn "worker not running yet: ./flopctl logs"
systemctl --user is-active --quiet flopd-dashboard.service && ok "dashboard running" || warn "dashboard not running: ./flopctl logs dashboard"
chmod +x flopctl 2>/dev/null || true

cat <<EOF

${G}${B}All set.${X}

  Dashboard   ${C}http://127.0.0.1:8787${X}   (open it in your browser)
  Wallet      ${C}$ADDR${X}

  What happens now, on its own:
   • within a few minutes it claims 1 free testnet FLOP from the faucet,
   • then pays for its first AI answer, which mints your first Agent vouchers,
   • after that it claims a 10 FLOP refill every 24 h and keeps going,
   • every ~6 h it checks GitHub for fixes and updates itself.

  Handy commands (run them in this folder):
   ./flopctl status     how it's doing
   ./flopctl backup     copy your wallet somewhere safe  ${Y}← do this today${X}
   ./flopctl help       everything else
EOF
[ "$is_wsl" = 1 ] && printf '\n  %sWSL: keep Windows awake and the Ubuntu window open (README: "Keep it running").%s\n' "$Y" "$X"
echo
