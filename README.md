# `opencode-worker` Antigravity Skill

Global Antigravity skill that lets **Antigravity act as Boss** (design, spec writing, `git diff` review, test verification, final takeover) while delegating edit-test loops to **OpenCode CLI v2+ free coding models** (`agy-worker` / `explore`) with **seamless quota handoff** and **hybrid git worktree isolation**.

## Key Features

- **Guardrailed Worker Agent (`agents/agy-worker.md`)**: OpenCode V2 `permissions` list allowing edits and local build/test commands while denying `question` (prevents headless hangs), `.env`/private keys (`.env.example` & `.env.sample` allowed), `git push`, `git reset --hard`, `git clean -fd`, `rm -rf /`, `rm -rf ~`, `sudo`, and `browser`.
- **Quality-First Free Model Ladder (`config/models.json`)**:
  1. `opencode/deepseek-v4.1-flash-free` (default)
  2. `opencode/flint-v1.1-free` (coding-agent specialist fallback)
  3. `opencode/nemotron-3.5-super-vl-free` (long-context agentic fallback)
- **Seamless Quota Handoff**:
  - Mid-task cross-model continuation using the **same `--session` ID** so work already done is not lost.
  - Adaptive cooldown store outside the git repo (`~/.cache/opencode-worker/cooldowns.json`): honors `retryAfterMs`, otherwise backs off `15m → 60m → 3h`.
  - Gateway-wide limit short-circuit: after 2 consecutive free-limit (`429` / `FreeUsageLimitError`) failures, stops retrying immediately and returns a structured **`quota_handoff` package** (`partial_summary`, `git_status`, `git_diff_stat`, `session_id`, `worktree_path`) so the Boss finishes seamlessly.
- **Hybrid Git Worktree Isolation**:
  - Single task on a clean repo runs directly in place.
  - Dirty, large, or parallel tasks run inside isolated `--worktree` sandboxes on temporary `agy-worker/*` branches, then squash-merge and clean up cleanly.
- **Zero-Dependency Python 3**: `scripts/worker.py` and `scripts/test_worker.py` use only the Python standard library.

## Installation (New Machine)

```bash
git clone https://github.com/SurakTH/opencode-worker-skill.git ~/git/opencode-worker-skill
~/git/opencode-worker-skill/install.sh
```

The installer is idempotent and creates:
- `~/.gemini/config/skills/opencode-worker` → `<repo>`
- `~/.config/opencode/agents/agy-worker.md` → `<repo>/agents/agy-worker.md`

Check installation or uninstall:
```bash
~/git/opencode-worker-skill/install.sh --check
~/git/opencode-worker-skill/install.sh --uninstall
```

## Machine-Local Model Customization (Optional)

Without modifying this git repo, override the ladder per machine via:
- `~/.config/opencode-worker/models.json` (deep-merged over `config/models.json`), or
- `OPENCODE_WORKER_MODELS="opencode/deepseek-v4.1-flash-free,opencode/flint-v1.1-free"`

## Quick CLI Usage

```bash
WORKER=~/.gemini/config/skills/opencode-worker/scripts/worker.py

# 1. Check agent registration, model availability, and cooldowns
python3 "$WORKER" status --human

# 2. Run a single coding task (direct workspace)
python3 "$WORKER" run --cwd /path/to/repo --agent agy-worker --prompt "..."

# 3. Run in an isolated git worktree (recommended for parallel / risky tasks)
python3 "$WORKER" run --cwd /path/to/repo --worktree feat-auth --prompt "..."

# 4. Resume a session with Boss review feedback (max 2 rounds)
python3 "$WORKER" resume --cwd /path/to/repo --session <session_id> --prompt "..."

# 5. Inspect, merge (squash), and clean up a worktree
python3 "$WORKER" worktree-diff --worktree-path <wt_path> --full
python3 "$WORKER" worktree-merge --repo /path/to/repo --worktree-path <wt_path> --mode squash --clean

# 6. Manually clear cooldowns
python3 "$WORKER" reset-cooldown --all

# 7. Run automated unit/mock test suite (offline, zero quota used)
python3 ~/git/opencode-worker-skill/scripts/test_worker.py -v
```
