#!/usr/bin/env bash
#
# Push this checkout to the Pi and install it. Run from a development machine.
#
#     ./scripts/deploy.sh                    # copy, install deps, run tests, install units
#     ./scripts/deploy.sh --code-only        # copy and restart; no pip, no units
#     ./scripts/deploy.sh --password-auth    # allow interactive SSH password prompts
#     ./scripts/deploy.sh --skip-tests       # deploy without running the test suite
#     ./scripts/deploy.sh --dry-run          # say what would happen
#
# Target: $AIPI5_HOST, default fuwenxu@aipi5.local.
#
# tar over ssh rather than rsync or `git archive`. rsync is not installed on a
# stock Pi OS image and this has to work on a device nobody has prepared;
# `git archive` is what AIA uses and needs this to be a git repository, which
# it is not yet. A tar stream needs nothing on either end that is not already
# there.
#
# **This script does not touch a `config/aipi5.yaml` the device already has.**
# The repository's copy lands beside it as `aipi5.yaml.new` and the settings
# that differ are printed. See `PROTECTED` below for the outage that taught us.

set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${AIPI5_HOST:-fuwenxu@aipi5.local}"
REMOTE="${AIPI5_REMOTE:-AIPI5}"

CODE_ONLY=0
DRY=0
SKIP_TESTS=0
SSH_BATCH=yes
for arg in "$@"; do
  case "$arg" in
    --code-only) CODE_ONLY=1 ;;
    --dry-run)   DRY=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    --password-auth) SSH_BATCH=no ;;
    *) echo "unknown option $arg" >&2; exit 2 ;;
  esac
done

log()  { printf '\n\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
run()  { if (( DRY )); then echo "  would run: $*"; else "$@"; fi; }

# What goes. Everything else — the venv, __pycache__, the models, the captured
# audio, the conversation database — either belongs to the device or is
# rebuilt there.
#
# `openai API.txt` is NOT in this list. The key is deployed once, by hand, by
# somebody who has decided to (see below); a deploy script that quietly ships a
# credential every time it runs is how a key ends up on a machine nobody meant
# to put it on.
INCLUDE=(aipi5 config scripts systemd tests requirements.txt README.md REPORT.md .gitignore)

# **`config/aipi5.yaml` is never overwritten once the device has one**, and
# that is not caution — it is a bug this script actually caused.
#
# The copy in this repository is a *default*, and one of those defaults is
# `call.enabled: false`, deliberately. The copy on the Pi is a *deployment*:
# it has calling switched on, `host: 127.0.0.1` and `tls: false` because
# `tailscale serve` terminates TLS in front of it, and whatever else somebody
# tuned for that room. Shipping the repository's version over the top turned
# video calling off and left the call server answering TLS on an address the
# tailnet proxy talks plain HTTP to — so the phone got a blank white page, and
# nothing in any log connected that to a deploy.
#
# A configuration file is state, not code. So the repository's copy arrives
# beside the device's as `aipi5.yaml.new`, the differences are printed, and a
# person decides. A device with no configuration at all still gets the
# defaults, which is what a first deploy needs.
#
# The other two files in `config/` are templates that setup scripts read and
# install elsewhere, not state anybody edits in place, so they still travel.
PROTECTED=config/aipi5.yaml

log "Target: $HOST:~/$REMOTE"

# Fail here rather than halfway through a tar stream. A deploy that dies with
# the code copied and the service not restarted leaves the Pi running the old
# code from a directory holding the new — which looks exactly like a change
# that had no effect.
if ! ssh -o "BatchMode=$SSH_BATCH" -o ConnectTimeout=8 "$HOST" 'true' 2>/dev/null; then
  warn "cannot reach $HOST using the selected SSH authentication mode."
  warn "Use --password-auth for interactive password login, or install a key:"
  warn "ssh-copy-id -i ~/.ssh/aipi5_ed25519.pub $HOST"
  exit 1
fi

log "Checking the Pi"
ssh "$HOST" 'bash -s' <<'REMOTE_CHECK'
set -e
printf '  hostname   %s\n' "$(hostname)"
printf '  model      %s\n' "$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo unknown)"
printf '  python     %s\n' "$(python3 --version 2>&1)"
if [ -d "$HOME/AI_Assit/aia" ]; then
  printf '  AIA        present at ~/AI_Assit\n'
else
  echo "  AIA        MISSING — AIPI5 imports its wake word, STT, TTS and router" >&2
  exit 1
fi
REMOTE_CHECK

# Ask before copying, not after: the answer decides what the tar may contain.
KEEP_CONFIG=0
if ssh -o "BatchMode=$SSH_BATCH" "$HOST" "test -f ~/$REMOTE/$PROTECTED" 2>/dev/null; then
  KEEP_CONFIG=1
fi

log "Copying"
if (( DRY )); then
  echo "  would copy: ${INCLUDE[*]}"
  if (( KEEP_CONFIG )); then
    echo "  would KEEP the device's $PROTECTED and land ours as $PROTECTED.new"
  else
    echo "  would install $PROTECTED (the device has none)"
  fi
else
  ssh "$HOST" "mkdir -p ~/$REMOTE"
  # --exclude on the *sending* side, so nothing large crosses the network and
  # nothing stale is written. The Pi's own venv and models must survive a
  # deploy: they are hundreds of megabytes and they are device-specific.
  EXCLUDES=(--exclude='__pycache__' --exclude='*.pyc' --exclude='.venv'
            --exclude='models' --exclude='.bench' --exclude='*.db*')
  (( KEEP_CONFIG )) && EXCLUDES+=("--exclude=$PROTECTED")

  tar -C "$ROOT" "${EXCLUDES[@]}" -czf - "${INCLUDE[@]}" \
    | ssh "$HOST" "tar -C ~/$REMOTE -xzf -"
  echo "  copied ${#INCLUDE[@]} paths"

  if (( KEEP_CONFIG )); then
    # Beside it, never over it. `scp` rather than adding it to the tar under a
    # different name, because tar cannot rename a member on the way out.
    scp -q "$ROOT/$PROTECTED" "$HOST:~/$REMOTE/$PROTECTED.new"
    echo "  kept the device's $PROTECTED"
    ssh "$HOST" "bash -s" <<REMOTE_CONFIG
set -e
cd ~/$REMOTE/config
if diff -q aipi5.yaml aipi5.yaml.new >/dev/null 2>&1; then
  # Identical, so there is nothing to merge and nothing to leave lying about.
  rm -f aipi5.yaml.new
  echo "  config is identical to the repository's — nothing to merge"
else
  echo "  config differs. Yours is untouched; the repository's is aipi5.yaml.new"
  echo "  ---- settings only in the new one (likely new features) ----"
  # Compared key-first with comments and blank lines stripped, because the
  # repository's copy carries pages of explanatory prose that is not a change
  # anybody needs to act on.
  keys() { grep -vE '^\s*#' "\$1" | grep -vE '^\s*\$' | sed 's/\s*#.*//'; }
  if ! diff <(keys aipi5.yaml) <(keys aipi5.yaml.new) | grep '^>' | sed 's/^>/   +/' | head -20; then
    echo "   (none — only comments differ)"
  fi
  echo "  ---- settings only in yours (your deployment) ----"
  diff <(keys aipi5.yaml) <(keys aipi5.yaml.new) | grep '^<' | sed 's/^</   -/' | head -20 || true
  echo "  Merge what you want:  diff -u ~/$REMOTE/config/aipi5.yaml{,.new}"
fi
REMOTE_CONFIG
  else
    echo "  installed $PROTECTED (the device had none)"
  fi
fi

if (( CODE_ONLY )); then
  log "Restarting (code only)"
  # Archives made on Windows do not carry Unix executable bits reliably. A
  # code-only deploy used to overwrite `aipi5-ui.sh` as mode 0644, leaving the
  # assistant alive but the touchscreen unit in a 203/EXEC restart loop. The
  # blank kiosk looked exactly like AIPI5 had failed to start at boot.
  run ssh "$HOST" "cd ~/$REMOTE && chmod +x scripts/*.sh && systemctl --user daemon-reload && systemctl --user restart aipi5 aipi5-ui"
  log "Done"
  exit 0
fi

log "Virtualenv and dependencies"
run ssh "$HOST" "bash -s" <<REMOTE_DEPS
set -e
cd ~/$REMOTE
[ -d .venv ] || python3 -m venv .venv
# AIA's requirements first: they are the voice path, and AIPI5's are three
# small packages on top. Both into the same venv, because AIPI5 imports AIA.
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r ~/AI_Assit/requirements.txt
.venv/bin/pip install --quiet -r requirements.txt
echo "  installed"
.venv/bin/python -c "import yaml, openai, anthropic, requests; print('  imports ok')"
REMOTE_DEPS

if (( SKIP_TESTS )); then
  log "Skipping tests (--skip-tests)"
else
  log "Tests, on the Pi"
  # The same 119 that pass on the development machine. Running them here catches
  # the thing a laptop cannot: a Python version difference, a package that
  # resolved to a different wheel on aarch64.
  run ssh "$HOST" "cd ~/$REMOTE && PYTHONIOENCODING=utf-8 .venv/bin/python -m unittest discover -s tests -t . 2>&1 | tail -4"
fi

log "Installing the services"
run ssh "$HOST" "cd ~/$REMOTE && chmod +x scripts/*.sh && ./scripts/install-service.sh"

log "Startup checks"
run ssh "$HOST" "journalctl --user -u aipi5 -n 60 --no-pager | sed -n '/startup checks/,/^.*ready/p'"

cat <<NOTE

  Deployed. Watch it work:

      ssh $HOST 'journalctl --user -u aipi5 -f'

  The API key is not deployed by this script. On the Pi, put it in:

      ~/.config/systemd/user/aipi5.service.d/10-anthropic-key.conf
      [Service]
      Environment=ANTHROPIC_API_KEY=sk-ant-...

  then 'systemctl --user daemon-reload && systemctl --user restart aipi5'.
  Step 6 of docs/raspberry-pi-deployment.md has the exact commands.

NOTE
