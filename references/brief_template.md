# Brief Templates for `opencode-worker`

Keep briefs tight, unambiguous, and verifiable. Flash/MoE coding workers perform best when scope, allowed files, and verification commands are explicit.

---

## 1. Implementation Brief (`--agent agy-worker`)

```markdown
## Goal
<1–2 sentences describing the exact outcome.>

## Scope
- Allowed files to edit/create: `<path1>`, `<path2>`
- Do NOT modify: `<unrelated files / configs / lockfiles>`
- Do NOT run `git commit` or `git push`.

## Requirements
1. <Specific requirement with exact function/class/route names and signatures>
2. <Edge cases to handle>
3. <Follow existing conventions in `<reference_file>`>

## Acceptance Criteria
- [ ] <Observable behavior 1>
- [ ] <Observable behavior 2>

## Verification
Run:
- `<exact test command>`
Fix any failures caused by your changes before finishing.

## Final Report Format
- **Changed files:** paths + 1-line summary each
- **Verification:** command + pass/fail output summary
- **Notes / Blockers:** assumptions made or remaining issues (or "None")
```

---

## 2. Read-Only Exploration Brief (`--agent explore`)

```markdown
## Question
<Exact question(s) the Boss needs answered.>

## Target Areas
- `<dir_or_glob>`

## Constraints
- Read-only. Do NOT create, edit, or delete files.
- Cite exact absolute file paths and line numbers for every finding.

## Output Format
1. Short summary (3–6 bullets)
2. Key files & symbols (`path:line` — role)
3. Relevant snippets/excerpts only (no full file dumps)
```

---

## 3. Review Fix Round Brief (`worker.py resume --session <id>`)

```markdown
## Review Feedback (Round <1 or 2> of 2)
The previous changes did not pass Boss review. Fix ONLY the items below:

1. `<file:line>` — <Exact bug / failing assertion / missing edge case>
   Expected: <exact expected behavior>
2. `<file:line>` — <Exact fix required>

## Do Not Touch
- Do not modify files outside: `<allowed files>`
- Keep existing passing behavior intact.

## Verification
Re-run: `<exact test command>` and report the result.
```

---

## 4. Boss Takeover Checklist (after `status == "quota_handoff"`)

When `worker.py` returns `"status": "quota_handoff"`:
1. Check `cwd` / `worktree_path`, `branch`, `session_id`, and `gateway_limit_suspected`.
2. Inspect `git status --short` and `git diff` in `worktree_path` (or `cwd`).
3. Compare what already exists against the original Acceptance Criteria.
4. Implement **only** the missing/incomplete parts directly as Boss.
5. Run all verification commands yourself.
6. If a worktree was used, run `worktree-merge --mode squash --clean` (or `worktree-clean` to discard).
