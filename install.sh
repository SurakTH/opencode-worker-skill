#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$HOME/.gemini/config/skills"
SKILL_LINK="$SKILL_DIR/opencode-worker"
AGENTS_DIR="$HOME/.config/opencode/agents"
AGENT_LINK="$AGENTS_DIR/agy-worker.md"
AGENT_SRC="$REPO_DIR/agents/agy-worker.md"

MODE="install"
if [[ "${1:-}" == "--check" ]]; then
  MODE="check"
elif [[ "${1:-}" == "--uninstall" ]]; then
  MODE="uninstall"
elif [[ -n "${1:-}" ]]; then
  echo "Usage: $0 [--check | --uninstall]" >&2
  exit 1
fi

check_link() {
  local link="$1"
  local expected="$2"
  if [[ -L "$link" ]]; then
    local target
    target="$(readlink -f "$link" 2>/dev/null || true)"
    local exp_resolved
    exp_resolved="$(readlink -f "$expected" 2>/dev/null || echo "$expected")"
    if [[ "$target" == "$exp_resolved" ]]; then
      echo "[OK]   $link -> $target"
      return 0
    else
      echo "[WARN] $link points to $target (expected $exp_resolved)"
      return 1
    fi
  elif [[ -e "$link" ]]; then
    echo "[WARN] $link exists and is NOT a symlink"
    return 1
  else
    echo "[MISS] $link"
    return 1
  fi
}

if [[ "$MODE" == "uninstall" ]]; then
  for link in "$SKILL_LINK" "$AGENT_LINK"; do
    if [[ -L "$link" ]]; then
      rm "$link"
      echo "Removed symlink: $link"
    elif [[ -e "$link" ]]; then
      echo "Skipped (not a symlink): $link" >&2
    fi
  done
  exit 0
fi

if [[ "$MODE" == "check" ]]; then
  ok=0
  check_link "$SKILL_LINK" "$REPO_DIR" || ok=1
  check_link "$AGENT_LINK" "$AGENT_SRC" || ok=1
  for cmd in python3 git opencode; do
    if command -v "$cmd" >/dev/null 2>&1; then
      echo "[OK]   $cmd ($(command -v "$cmd"))"
    else
      echo "[MISS] $cmd not found in PATH"
      ok=1
    fi
  done
  if command -v opencode >/dev/null 2>&1; then
    python3 "$REPO_DIR/scripts/worker.py" status --human || ok=1
  fi
  exit "$ok"
fi

# Default: install
mkdir -p "$SKILL_DIR" "$AGENTS_DIR"

for pair in "$SKILL_LINK|$REPO_DIR" "$AGENT_LINK|$AGENT_SRC"; do
  link="${pair%%|*}"
  target="${pair##*|}"
  if [[ -e "$link" && ! -L "$link" ]]; then
    backup="${link}.bak.$(date +%Y%m%d%H%M%S)"
    mv "$link" "$backup"
    echo "Backed up existing non-symlink to: $backup"
  fi
  ln -sfn "$target" "$link"
  echo "Linked: $link -> $target"
done

chmod +x "$REPO_DIR/scripts/worker.py" "$REPO_DIR/scripts/test_worker.py" "$REPO_DIR/install.sh"

echo ""
echo "=== Dependency & Health Check ==="
for cmd in python3 git opencode; do
  if command -v "$cmd" >/dev/null 2>&1; then
    echo "[OK]   $cmd ($(command -v "$cmd"))"
  else
    echo "[WARN] $cmd not found in PATH"
  fi
done

if command -v opencode >/dev/null 2>&1; then
  echo ""
  python3 "$REPO_DIR/scripts/worker.py" status --human
fi

echo ""
echo "Installation complete."
