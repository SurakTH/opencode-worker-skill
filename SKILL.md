---
name: opencode-worker
description: >-
  Orchestrate OpenCode CLI free coding models (DeepSeek V4.1 Flash -> Flint 1.1 ->
  Nemotron 3.5 Super VL) as guardrailed headless workers under Antigravity (Boss)
  with hybrid git worktree isolation, session-based review loops, and seamless
  quota handoff. Activate immediately when the user asks to delegate to OpenCode,
  DeepSeek, or a worker ("ให้ลูกน้องทำ" / Boss-Worker mode). When unprompted on a
  large, well-specified coding task (3+ files, repetitive refactor, bulk tests,
  parallel subtasks, or broad exploration), briefly ask the user before running
  this skill instead of delegating silently.
---

# `opencode-worker` Skill

Use Antigravity as **Boss** (architecture, spec writing, `git diff` review, test verification, final takeover) and OpenCode CLI (`v2+`) free models as **Workers** (repetitive edit-test loops).

Worker CLI: `python3 ~/.gemini/config/skills/opencode-worker/scripts/worker.py`
Brief templates: [brief_template.md](./references/brief_template.md)

## 1. Trigger & Confirmation Rule

- **User explicitly mentions OpenCode / DeepSeek / worker / `opencode-worker`:** activate immediately.
- **Unprompted but task is a strong fit:** ask **one short confirmation line** before running `worker.py`. Never delegate silently.

## 2. Delegate vs Do Directly

| Delegate to Worker (`agy-worker` / `explore`) | Boss Does Directly |
| :--- | :--- |
| Well-specified CRUD, API routes, UI components, boilerplate | Small edits (1–2 files, < 5 min) |
| Repetitive multi-file refactors (rename, typing, migrations) | Architecture, auth/security, payments, concurrency |
| Bulk unit / integration test generation | Mysterious bugs with unknown root cause |
| Parallel independent subtasks (`--worktree`) | Browser UI automation or Antigravity-specific tools |
| Broad read-only codebase exploration (`--agent explore`) | High-blast-radius changes where mistakes are costly |

## 3. Hybrid Git Safety Protocol

1. **Single task on a clean repo:** run `git status --short` first. If clean, run directly in `--cwd <repo>`.
2. **Dirty repo, large/risky refactor, or parallel subtasks (2+ workers):** **always** pass `--worktree <name>` so each worker runs in an isolated git worktree under a temporary `agy-worker/*` branch. Assign **disjoint file scopes** to parallel workers.

## 4. Dispatching Work

Check worker readiness and cooldowns anytime:
```bash
python3 ~/.gemini/config/skills/opencode-worker/scripts/worker.py status --human
```

**Implementation task (`agy-worker`, default):**
```bash
python3 ~/.gemini/config/skills/opencode-worker/scripts/worker.py run \
  --cwd /path/to/repo \
  --agent agy-worker \
  --prompt "..." \
  [--worktree feat-name] \
  [--file path/to/spec.md]
```

**Read-only exploration (`explore`):**
```bash
python3 ~/.gemini/config/skills/opencode-worker/scripts/worker.py run \
  --cwd /path/to/repo \
  --agent explore \
  --prompt "..."
```

Keep briefs narrow and explicit — use [brief_template.md](./references/brief_template.md). Do not trust the worker's self-report without reviewing the actual diff and running verification yourself.

## 5. Handling Seamless Quota Handoff (`status == "quota_handoff"`)

The wrapper automatically rotates across the configured quality ladder:
`opencode/deepseek-v4.1-flash-free` → `opencode/flint-v1.1-free` → `opencode/nemotron-3.5-super-vl-free`

- If a model hits a rate limit mid-task, `worker.py` records an adaptive cooldown (`~/.cache/opencode-worker/cooldowns.json`) and resumes the **same `--session`** on the next healthy model.
- If **2 consecutive models** hit a free gateway limit (`FreeUsageLimitError` / `429`), or all models are on cooldown, `worker.py` exits with code `2` and prints JSON with `"status": "quota_handoff"`.

When you receive `"status": "quota_handoff"`:
1. Do **NOT** panic, retry in a loop, or redo the whole task from scratch.
2. Read `partial_summary`, `git_status`, `git_diff_stat`, `cwd`, `worktree_path`, and `branch` from the JSON output.
3. Inspect the actual modified/untracked files in `worktree_path` (or `cwd`).
4. Finish only the remaining work directly as Boss, run the verification tests, and merge/clean up any worktree.

## 6. Boss Review & Revision Loop (Max 2 Rounds)

1. Inspect actual changes:
   - Direct workspace: `git status --short && git diff`
   - Isolated worktree: `python3 ~/.gemini/config/skills/opencode-worker/scripts/worker.py worktree-diff --worktree-path <path> --full`
2. Run the project's test/build/lint commands yourself.
3. If something fails and **revision round ≤ 2**: send targeted fixes back into the same session:
   ```bash
   python3 ~/.gemini/config/skills/opencode-worker/scripts/worker.py resume \
     --cwd <cwd_or_worktree_path> \
     --session <session_id> \
     --prompt "..."
   ```
4. If still failing after **2 revision rounds**: stop delegating and finish the task directly as Boss.

## 7. Worktree Integration & Cleanup

After a worktree passes Boss review and tests:
```bash
python3 ~/.gemini/config/skills/opencode-worker/scripts/worker.py worktree-merge \
  --repo /path/to/main-repo \
  --worktree-path <wt_path> \
  --mode squash \
  --clean
```
This stages the squashed changes into the main repo (ready for Boss/User inspection and commit), removes the temporary worktree, deletes the `agy-worker/*` branch, and prunes git worktree metadata. To discard a failed worktree without merging, run `worktree-clean` instead.
