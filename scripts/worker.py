#!/usr/bin/env python3
"""OpenCode Boss-Worker Orchestration CLI.

Zero-dependency Python 3 wrapper around OpenCode CLI v2+ providing:
- NDJSON output parsing (sessionID, text summary, tokens, cost, errors)
- Quality-first free-model fallback ladder with mid-session continuation
- Adaptive cooldown store outside the git repo (~/.cache/opencode-worker/cooldowns.json)
- Gateway-wide free-limit short-circuit -> structured Boss Handoff Package
- Hybrid git worktree isolation (create, diff, squash/merge, safe clean)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "models.json"

CONTINUATION_PROMPT = (
    "The previous model hit a rate/quota limit mid-task. Continue from where it stopped "
    "in this session: inspect current modified/untracked files first (`git status` / "
    "`git diff`) so you do not redo completed work, then finish all remaining requirements "
    "and run the verification commands. End with the standard concise structured report."
)

RATE_LIMIT_PATTERNS = [
    re.compile(r"\b429\b"),
    re.compile(r"freeusagelimiterror", re.IGNORECASE),
    re.compile(r"free\s+usage\s+limit", re.IGNORECASE),
    re.compile(r"rate[\s_-]?limit", re.IGNORECASE),
    re.compile(r"too\s+many\s+requests", re.IGNORECASE),
    re.compile(r"quota\s+exceeded", re.IGNORECASE),
    re.compile(r"usage\s+limit\s+(?:reached|exceeded)", re.IGNORECASE),
    re.compile(r"overloaded", re.IGNORECASE),
    re.compile(r"temporarily\s+unavailable", re.IGNORECASE),
    re.compile(r"\b503\b"),
    re.compile(r"\b529\b"),
    re.compile(r"retry[\s_-]?after", re.IGNORECASE),
]

GATEWAY_FREE_PATTERNS = [
    re.compile(r"freeusagelimiterror", re.IGNORECASE),
    re.compile(r"free\s+usage\s+limit", re.IGNORECASE),
    re.compile(r"\b429\b"),
]

RETRY_AFTER_MS_PATTERNS = [
    re.compile(r'retryAfterMs["\']?\s*[:=]\s*(\d+)', re.IGNORECASE),
    re.compile(r'retry_after_ms["\']?\s*[:=]\s*(\d+)', re.IGNORECASE),
]

RETRY_AFTER_SEC_PATTERNS = [
    re.compile(r'retry[\s_-]?after["\']?\s*[:=]\s*(\d+(?:\.\d+)?)\s*s?\b', re.IGNORECASE),
]

PROTECTED_BRANCHES = {"main", "master", "develop", "dev", "production", "prod"}


# ---------------------------------------------------------------------------
# Configuration & Paths
# ---------------------------------------------------------------------------

def get_config_override_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "opencode-worker" / "models.json"


def get_cooldown_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "opencode-worker" / "cooldowns.json"


def get_worktree_base_dir() -> Path:
    env_dir = os.environ.get("OPENCODE_WORKER_WORKTREE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(tempfile.gettempdir()) / "agy-opencode-worktrees"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_config(
    config_path: Path | None = None,
    override_path: Path | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "models": [
            "opencode/deepseek-v4.1-flash-free",
            "opencode/flint-v1.1-free",
            "opencode/nemotron-3.5-super-vl-free",
        ],
        "default_agent": "agy-worker",
        "default_timeout_sec": 300,
        "max_review_rounds": 2,
        "cooldown": {
            "initial_sec": 900,
            "backoff_multiplier": 4,
            "max_sec": 10800,
            "gateway_limit_consecutive_failures": 2,
        },
    }
    cfg = defaults
    base_path = config_path or DEFAULT_CONFIG_PATH
    if base_path.is_file():
        with base_path.open("r", encoding="utf-8") as f:
            cfg = _deep_merge(cfg, json.load(f))

    ov_path = override_path or get_config_override_path()
    if ov_path.is_file():
        with ov_path.open("r", encoding="utf-8") as f:
            cfg = _deep_merge(cfg, json.load(f))

    env_models = os.environ.get("OPENCODE_WORKER_MODELS", "").strip()
    if env_models:
        parsed_models = [m.strip() for m in env_models.split(",") if m.strip()]
        if parsed_models:
            cfg["models"] = parsed_models

    return cfg


def get_available_models() -> list[str] | None:
    try:
        proc = subprocess.run(
            ["opencode", "models"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    models: list[str] = []
    for line in proc.stdout.splitlines():
        item = line.strip()
        if item and "/" in item and not item.startswith("#"):
            models.append(item)
    return models if models else None


def resolve_model_ladder(
    config: dict[str, Any],
    requested_model: str | None = None,
    no_fallback: bool = False,
    available_models: list[str] | None = None,
) -> list[str]:
    configured = list(config.get("models", []))
    if requested_model:
        if no_fallback:
            return [requested_model]
        candidates = [requested_model] + [m for m in configured if m != requested_model]
    else:
        candidates = configured

    if available_models is None:
        return candidates

    avail_set = set(available_models)
    filtered = [m for m in candidates if m in avail_set]
    if requested_model and requested_model not in filtered:
        # Keep explicitly requested model first so caller sees a clear error if invalid.
        filtered.insert(0, requested_model)
    return filtered or candidates


def is_agy_worker_installed() -> bool:
    try:
        proc = subprocess.run(
            ["opencode", "debug", "agents"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0:
            return False
        agents = json.loads(proc.stdout)
        return any(isinstance(a, dict) and a.get("id") == "agy-worker" for a in agents)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return False


# ---------------------------------------------------------------------------
# Adaptive Cooldown Store
# ---------------------------------------------------------------------------

def load_cooldowns(path: Path | None = None) -> dict[str, dict[str, Any]]:
    cp = path or get_cooldown_path()
    if not cp.is_file():
        return {}
    try:
        with cp.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_cooldowns(data: dict[str, dict[str, Any]], path: Path | None = None) -> None:
    cp = path or get_cooldown_path()
    cp.parent.mkdir(parents=True, exist_ok=True)
    tmp = cp.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    tmp.replace(cp)


def is_on_cooldown(
    model: str,
    now: float | None = None,
    path: Path | None = None,
) -> tuple[bool, float, dict[str, Any] | None]:
    ts = time.time() if now is None else now
    data = load_cooldowns(path)
    entry = data.get(model)
    if not isinstance(entry, dict):
        return False, 0.0, None
    until = float(entry.get("until", 0.0))
    remaining = until - ts
    if remaining > 0:
        return True, remaining, entry
    return False, 0.0, entry


def record_cooldown(
    model: str,
    reason: str,
    retry_after_ms: int | float | None = None,
    config: dict[str, Any] | None = None,
    now: float | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    cfg = (config or load_config()).get("cooldown", {})
    initial_sec = float(cfg.get("initial_sec", 900))
    multiplier = float(cfg.get("backoff_multiplier", 4))
    max_sec = float(cfg.get("max_sec", 10800))
    ts = time.time() if now is None else now

    data = load_cooldowns(path)
    prev = data.get(model) if isinstance(data.get(model), dict) else None

    if prev and (ts - float(prev.get("until", 0.0))) < 21600:
        strikes = int(prev.get("strikes", 0)) + 1
    else:
        strikes = 1

    if retry_after_ms is not None and retry_after_ms > 0:
        duration = max(60.0, min(float(retry_after_ms) / 1000.0, max_sec))
    else:
        duration = min(initial_sec * (multiplier ** (strikes - 1)), max_sec)

    entry = {
        "until": ts + duration,
        "duration_sec": round(duration, 1),
        "strikes": strikes,
        "reason": reason[:300],
        "updated_at": ts,
    }
    data[model] = entry
    save_cooldowns(data, path)
    return entry


def clear_cooldown(model: str, path: Path | None = None) -> bool:
    data = load_cooldowns(path)
    if model in data:
        del data[model]
        save_cooldowns(data, path)
        return True
    return False


def clear_all_cooldowns(path: Path | None = None) -> int:
    data = load_cooldowns(path)
    count = len(data)
    save_cooldowns({}, path)
    return count


# ---------------------------------------------------------------------------
# NDJSON Parsing & Error Classification
# ---------------------------------------------------------------------------

def _find_retry_after_ms_in_obj(obj: Any) -> int | None:
    if isinstance(obj, dict):
        for key in ("retryAfterMs", "retry_after_ms"):
            val = obj.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)
        for key in ("retryAfter", "retry_after"):
            val = obj.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return int(val * 1000) if val < 86400 else int(val)
        for val in obj.values():
            found = _find_retry_after_ms_in_obj(val)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_retry_after_ms_in_obj(item)
            if found is not None:
                return found
    return None


def extract_retry_after_ms(text: str) -> int | None:
    if not text:
        return None
    for pat in RETRY_AFTER_MS_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                val = int(m.group(1))
                if val > 0:
                    return val
            except ValueError:
                pass
    for pat in RETRY_AFTER_SEC_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                val = float(m.group(1))
                if val > 0:
                    return int(val * 1000)
            except ValueError:
                pass
    return None


def parse_ndjson(raw_stdout: str) -> dict[str, Any]:
    session_id: str | None = None
    text_parts: list[str] = []
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    cost = 0.0
    finish_reasons: list[str] = []
    errors: list[str] = []
    retry_after_ms: int | None = None
    tools_used: list[str] = []

    for line in raw_stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        if not s.startswith("{"):
            continue
        try:
            evt = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue

        if not session_id:
            sid = evt.get("sessionID") or evt.get("session_id")
            if isinstance(sid, str) and sid:
                session_id = sid

        part = evt.get("part") if isinstance(evt.get("part"), dict) else {}
        if not session_id:
            sid = part.get("sessionID") or part.get("session_id")
            if isinstance(sid, str) and sid:
                session_id = sid

        if retry_after_ms is None:
            retry_after_ms = _find_retry_after_ms_in_obj(evt)

        evt_type = str(evt.get("type", ""))
        if evt_type == "text":
            txt = part.get("text") if "text" in part else evt.get("text")
            if isinstance(txt, str) and txt:
                text_parts.append(txt)
        elif evt_type == "step_finish":
            reason = part.get("reason")
            if isinstance(reason, str) and reason:
                finish_reasons.append(reason)
            c = part.get("cost")
            if isinstance(c, (int, float)):
                cost += float(c)
            tok = part.get("tokens")
            if isinstance(tok, dict):
                tokens["input"] += int(tok.get("input", 0) or 0)
                tokens["output"] += int(tok.get("output", 0) or 0)
                tokens["reasoning"] += int(tok.get("reasoning", 0) or 0)
                cache = tok.get("cache")
                if isinstance(cache, dict):
                    tokens["cache_read"] += int(cache.get("read", 0) or 0)
                    tokens["cache_write"] += int(cache.get("write", 0) or 0)
        elif evt_type in ("error", "session_error"):
            err_obj = evt.get("error") or part.get("error") or evt.get("message") or evt
            if isinstance(err_obj, str):
                errors.append(err_obj)
            else:
                errors.append(json.dumps(err_obj, ensure_ascii=False))
        elif evt_type in ("tool_use", "tool_call", "tool"):
            name = part.get("tool") or part.get("name") or evt.get("tool") or evt.get("name")
            if isinstance(name, str) and name and name not in tools_used:
                tools_used.append(name)

    return {
        "session_id": session_id,
        "text_parts": text_parts,
        "summary": "\n".join(text_parts).strip(),
        "tokens": tokens,
        "cost": round(cost, 8),
        "finish_reasons": finish_reasons,
        "errors": errors,
        "retry_after_ms": retry_after_ms,
        "tools_used": tools_used,
    }


def is_rate_limit_or_quota(
    text: str,
    returncode: int = 0,
    parsed: dict[str, Any] | None = None,
) -> bool:
    if parsed and parsed.get("retry_after_ms"):
        return True
    chunks = [text or ""]
    if parsed:
        chunks.extend(parsed.get("errors", []))
    combined = "\n".join(chunks)
    if returncode == 0 and not (parsed and parsed.get("errors")):
        return False
    return any(p.search(combined) for p in RATE_LIMIT_PATTERNS)


def is_gateway_free_limit(text: str, parsed: dict[str, Any] | None = None) -> bool:
    chunks = [text or ""]
    if parsed:
        chunks.extend(parsed.get("errors", []))
    combined = "\n".join(chunks)
    return any(p.search(combined) for p in GATEWAY_FREE_PATTERNS)


# ---------------------------------------------------------------------------
# Git & Worktree Helpers
# ---------------------------------------------------------------------------

def _run_git(args: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
    )


def get_git_repo_root(cwd: Path) -> Path | None:
    proc = _run_git(["rev-parse", "--show-toplevel"], cwd)
    if proc.returncode != 0:
        return None
    root = proc.stdout.strip()
    return Path(root) if root else None


def get_git_snapshot(cwd: Path) -> dict[str, str]:
    root = get_git_repo_root(cwd)
    if root is None:
        return {"git_status": "", "git_diff_stat": ""}
    st = _run_git(["status", "--short"], root)
    ds = _run_git(["diff", "--stat"], root)
    return {
        "git_status": st.stdout.strip() if st.returncode == 0 else "",
        "git_diff_stat": ds.stdout.strip() if ds.returncode == 0 else "",
    }


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-").lower()
    return slug or "task"


def create_worktree(repo_dir: Path, name: str) -> tuple[Path, str]:
    root = get_git_repo_root(repo_dir)
    if root is None:
        raise RuntimeError(f"Not a git repository: {repo_dir}")

    slug = _slugify(name)
    ts = time.strftime("%Y%m%d-%H%M%S")
    branch = f"agy-worker/{slug}-{ts}"
    base_dir = get_worktree_base_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    wt_path = base_dir / f"{root.name}-{slug}-{ts}"

    proc = _run_git(["worktree", "add", "-b", branch, str(wt_path), "HEAD"], root)
    if proc.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return wt_path, branch


def get_worktree_branch(wt_path: Path) -> str | None:
    proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], wt_path)
    if proc.returncode != 0:
        return None
    br = proc.stdout.strip()
    return br if br and br != "HEAD" else None


def worktree_diff(wt_path: Path, full: bool = False) -> dict[str, Any]:
    if not wt_path.exists():
        return {"ok": False, "error": f"Worktree path does not exist: {wt_path}"}
    branch = get_worktree_branch(wt_path)
    st = _run_git(["status", "--short"], wt_path)
    ds = _run_git(["diff", "--stat"], wt_path)
    untracked = _run_git(["ls-files", "--others", "--exclude-standard"], wt_path)
    res: dict[str, Any] = {
        "ok": True,
        "worktree_path": str(wt_path),
        "branch": branch,
        "git_status": st.stdout.strip(),
        "git_diff_stat": ds.stdout.strip(),
        "untracked_files": [ln for ln in untracked.stdout.splitlines() if ln.strip()],
    }
    if full:
        df = _run_git(["diff"], wt_path)
        res["git_diff"] = df.stdout
    return res


def worktree_clean(
    repo_dir: Path,
    wt_path: Path | None = None,
    branch: str | None = None,
) -> dict[str, Any]:
    root = get_git_repo_root(repo_dir)
    if root is None:
        return {"ok": False, "error": f"Not a git repository: {repo_dir}"}

    detected_branch = branch
    if wt_path and wt_path.exists() and not detected_branch:
        detected_branch = get_worktree_branch(wt_path)

    if detected_branch and detected_branch in PROTECTED_BRANCHES:
        return {
            "ok": False,
            "error": f"Refusing to delete protected branch: {detected_branch}",
        }

    actions: list[str] = []
    if wt_path and wt_path.exists():
        rm = _run_git(["worktree", "remove", "--force", str(wt_path)], root)
        if rm.returncode != 0:
            return {
                "ok": False,
                "error": f"git worktree remove failed: {rm.stderr.strip() or rm.stdout.strip()}",
            }
        actions.append(f"removed_worktree:{wt_path}")

    _run_git(["worktree", "prune"], root)
    actions.append("pruned_worktrees")

    if detected_branch:
        if not detected_branch.startswith("agy-worker/"):
            return {
                "ok": False,
                "error": f"Refusing to delete non-worker branch: {detected_branch}",
                "actions": actions,
            }
        bd = _run_git(["branch", "-D", detected_branch], root)
        if bd.returncode == 0:
            actions.append(f"deleted_branch:{detected_branch}")

    return {"ok": True, "repo": str(root), "actions": actions}


def worktree_merge(
    repo_dir: Path,
    wt_path: Path,
    branch: str | None = None,
    mode: str = "squash",
    clean: bool = False,
) -> dict[str, Any]:
    root = get_git_repo_root(repo_dir)
    if root is None:
        return {"ok": False, "error": f"Not a git repository: {repo_dir}"}
    if not wt_path.exists():
        return {"ok": False, "error": f"Worktree path does not exist: {wt_path}"}

    wt_branch = branch or get_worktree_branch(wt_path)
    if not wt_branch:
        return {"ok": False, "error": f"Could not determine branch for worktree: {wt_path}"}

    # Ensure all edits (including untracked files) in the worktree are committed on its branch.
    st = _run_git(["status", "--short"], wt_path)
    auto_committed = False
    if st.stdout.strip():
        add_proc = _run_git(["add", "-A"], wt_path)
        if add_proc.returncode != 0:
            return {"ok": False, "error": f"git add failed: {add_proc.stderr.strip()}"}
        commit_proc = _run_git(
            [
                "-c", "user.name=agy-worker",
                "-c", "user.email=agy-worker@local",
                "commit", "-m", f"chore(worker): snapshot {wt_branch}",
            ],
            wt_path,
        )
        if commit_proc.returncode != 0:
            return {"ok": False, "error": f"git commit in worktree failed: {commit_proc.stderr.strip() or commit_proc.stdout.strip()}"}
        auto_committed = True

    if mode == "squash":
        mg = _run_git(["merge", "--squash", wt_branch], root)
    else:
        mg = _run_git(
            [
                "-c", "user.name=agy-worker",
                "-c", "user.email=agy-worker@local",
                "merge", "--no-ff", "--no-edit", wt_branch,
            ],
            root,
        )
    if mg.returncode != 0:
        return {
            "ok": False,
            "error": f"git merge ({mode}) failed: {mg.stderr.strip() or mg.stdout.strip()}",
            "branch": wt_branch,
            "worktree_path": str(wt_path),
        }

    result: dict[str, Any] = {
        "ok": True,
        "repo": str(root),
        "branch": wt_branch,
        "worktree_path": str(wt_path),
        "mode": mode,
        "auto_committed_in_worktree": auto_committed,
        "merge_output": (mg.stdout + mg.stderr).strip(),
    }

    if clean:
        clean_res = worktree_clean(root, wt_path=wt_path, branch=wt_branch)
        result["cleaned"] = clean_res

    return result


# ---------------------------------------------------------------------------
# OpenCode Execution & Seamless Quota Handoff
# ---------------------------------------------------------------------------

def _default_run_opencode(
    cmd: list[str],
    cwd: Path,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _build_opencode_cmd(
    prompt: str,
    agent: str,
    model: str,
    session_id: str | None = None,
    files: list[str] | None = None,
    title: str | None = None,
) -> list[str]:
    cmd = [
        "opencode", "run",
        "--standalone",
        "--auto",
        "--format", "json",
        "--agent", agent,
        "--model", model,
    ]
    if session_id:
        cmd.extend(["--session", session_id])
    else:
        cmd.append("--archived")
    if title and not session_id:
        cmd.extend(["--title", title])
    if files:
        for fpath in files:
            cmd.extend(["--file", fpath])
    cmd.append(prompt)
    return cmd


def execute_with_handoff(
    prompt: str,
    cwd: Path,
    agent: str = "agy-worker",
    requested_model: str | None = None,
    session_id: str | None = None,
    files: list[str] | None = None,
    title: str | None = None,
    timeout: int | None = None,
    no_fallback: bool = False,
    ignore_cooldown: bool = False,
    worktree_name: str | None = None,
    config: dict[str, Any] | None = None,
    cooldown_path: Path | None = None,
    available_models: list[str] | None = ...,  # type: ignore[assignment]
    runner: Callable[[list[str], Path, int], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[dict[str, Any], int]:
    cfg = config or load_config()
    eff_timeout = int(timeout if timeout is not None else cfg.get("default_timeout_sec", 300))
    gw_threshold = int(cfg.get("cooldown", {}).get("gateway_limit_consecutive_failures", 2))
    run_fn = runner or _default_run_opencode

    worktree_path: Path | None = None
    branch: str | None = None
    target_cwd = cwd.resolve()

    if worktree_name:
        try:
            worktree_path, branch = create_worktree(target_cwd, worktree_name)
            target_cwd = worktree_path
        except RuntimeError as exc:
            return (
                {
                    "status": "error",
                    "ok": False,
                    "error": str(exc),
                    "cwd": str(target_cwd),
                },
                1,
            )

    if available_models is ...:
        avail = get_available_models()
    else:
        avail = available_models

    ladder = resolve_model_ladder(
        cfg,
        requested_model=requested_model,
        no_fallback=no_fallback,
        available_models=avail,
    )

    skipped_cooldown: list[dict[str, Any]] = []
    candidates: list[str] = []
    for m in ladder:
        if not ignore_cooldown:
            cooling, rem, entry = is_on_cooldown(m, path=cooldown_path)
            if cooling:
                skipped_cooldown.append(
                    {
                        "model": m,
                        "remaining_sec": round(rem, 1),
                        "strikes": entry.get("strikes", 1) if entry else 1,
                        "reason": entry.get("reason", "") if entry else "",
                    }
                )
                continue
        candidates.append(m)

    attempts: list[dict[str, Any]] = []
    current_session = session_id
    initial_session = session_id
    partial_summary = ""
    total_tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    total_cost = 0.0
    consecutive_rate_limits = 0
    gateway_limit_suspected = False
    handoff_occurred = False
    t_start_all = time.time()

    for idx, model in enumerate(candidates):
        is_continuation = current_session is not None and current_session != initial_session
        effective_prompt = CONTINUATION_PROMPT if is_continuation else prompt
        if idx > 0:
            handoff_occurred = True

        cmd = _build_opencode_cmd(
            prompt=effective_prompt,
            agent=agent,
            model=model,
            session_id=current_session,
            files=None if current_session else files,
            title=title,
        )

        t0 = time.time()
        try:
            proc = run_fn(cmd, target_cwd, eff_timeout)
        except subprocess.TimeoutExpired:
            dur = round(time.time() - t0, 2)
            attempts.append(
                {
                    "model": model,
                    "ok": False,
                    "duration_sec": dur,
                    "error": f"timeout after {eff_timeout}s",
                    "session_id": current_session,
                    "continued_session": is_continuation,
                }
            )
            snap = get_git_snapshot(target_cwd)
            return (
                {
                    "status": "error",
                    "ok": False,
                    "error": f"timeout after {eff_timeout}s",
                    "model_used": model,
                    "session_id": current_session,
                    "cwd": str(target_cwd),
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": branch,
                    "duration_sec": round(time.time() - t_start_all, 2),
                    "partial_summary": partial_summary,
                    "attempts": attempts,
                    **snap,
                },
                1,
            )
        except OSError as exc:
            dur = round(time.time() - t0, 2)
            attempts.append(
                {
                    "model": model,
                    "ok": False,
                    "duration_sec": dur,
                    "error": str(exc),
                    "session_id": current_session,
                }
            )
            return (
                {
                    "status": "error",
                    "ok": False,
                    "error": f"Failed to run opencode CLI: {exc}",
                    "cwd": str(target_cwd),
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": branch,
                    "attempts": attempts,
                },
                1,
            )

        dur = round(time.time() - t0, 2)
        parsed = parse_ndjson(proc.stdout or "")
        if parsed["session_id"]:
            current_session = parsed["session_id"]
        if parsed["summary"]:
            partial_summary = parsed["summary"]
        for tk in total_tokens:
            total_tokens[tk] += parsed["tokens"][tk]
        total_cost += parsed["cost"]

        combined_err_text = "\n".join(
            part for part in [proc.stderr or "", *parsed["errors"]] if part
        ).strip()
        if not combined_err_text and proc.returncode != 0:
            combined_err_text = (proc.stdout or "").strip()[-500:]

        has_fatal_error = proc.returncode != 0 or bool(parsed["errors"])
        if not has_fatal_error:
            clear_cooldown(model, path=cooldown_path)
            attempts.append(
                {
                    "model": model,
                    "ok": True,
                    "duration_sec": dur,
                    "error": None,
                    "retry_after_ms": None,
                    "session_id": current_session,
                    "continued_session": is_continuation,
                }
            )
            return (
                {
                    "status": "ok",
                    "ok": True,
                    "model_used": model,
                    "agent": agent,
                    "session_id": current_session,
                    "cwd": str(target_cwd),
                    "worktree_path": str(worktree_path) if worktree_path else None,
                    "branch": branch,
                    "duration_sec": round(time.time() - t_start_all, 2),
                    "tokens": total_tokens,
                    "cost": round(total_cost, 8),
                    "tools_used": parsed["tools_used"],
                    "summary": parsed["summary"],
                    "handoff_occurred": handoff_occurred,
                    "skipped_cooldown": skipped_cooldown,
                    "attempts": attempts,
                },
                0,
            )

        retry_ms = parsed["retry_after_ms"] or extract_retry_after_ms(combined_err_text)
        rate_limited = is_rate_limit_or_quota(combined_err_text, proc.returncode, parsed)
        attempts.append(
            {
                "model": model,
                "ok": False,
                "duration_sec": dur,
                "error": combined_err_text[:400] or f"exit code {proc.returncode}",
                "rate_limited": rate_limited,
                "retry_after_ms": retry_ms,
                "session_id": current_session,
                "continued_session": is_continuation,
            }
        )

        if rate_limited:
            record_cooldown(
                model,
                reason=combined_err_text[:200] or f"rate limit (exit {proc.returncode})",
                retry_after_ms=retry_ms,
                config=cfg,
                path=cooldown_path,
            )
            consecutive_rate_limits += 1
            if consecutive_rate_limits >= gw_threshold and is_gateway_free_limit(
                combined_err_text, parsed
            ):
                gateway_limit_suspected = True
                break
            continue

        # Non-rate-limit error: fail immediately instead of masking real errors.
        snap = get_git_snapshot(target_cwd)
        return (
            {
                "status": "error",
                "ok": False,
                "error": combined_err_text[:600] or f"opencode exited with code {proc.returncode}",
                "model_used": model,
                "session_id": current_session,
                "cwd": str(target_cwd),
                "worktree_path": str(worktree_path) if worktree_path else None,
                "branch": branch,
                "duration_sec": round(time.time() - t_start_all, 2),
                "partial_summary": partial_summary,
                "attempts": attempts,
                **snap,
            },
            1,
        )

    # All models exhausted / on cooldown / gateway-wide limit suspected -> Boss Handoff Package
    snap = get_git_snapshot(target_cwd)
    cooldowns = load_cooldowns(cooldown_path)
    reason = (
        "Gateway-wide free usage limit detected across consecutive models."
        if gateway_limit_suspected
        else "All configured free OpenCode models are rate-limited or on cooldown."
    )
    return (
        {
            "status": "quota_handoff",
            "ok": False,
            "reason": reason,
            "gateway_limit_suspected": gateway_limit_suspected,
            "session_id": current_session,
            "cwd": str(target_cwd),
            "worktree_path": str(worktree_path) if worktree_path else None,
            "branch": branch,
            "duration_sec": round(time.time() - t_start_all, 2),
            "tokens": total_tokens,
            "cost": round(total_cost, 8),
            "partial_summary": partial_summary,
            "git_status": snap["git_status"],
            "git_diff_stat": snap["git_diff_stat"],
            "skipped_cooldown": skipped_cooldown,
            "attempts": attempts,
            "cooldowns": cooldowns,
            "next_action_for_boss": (
                "Inspect git_status/git_diff_stat in cwd/worktree_path and finish the "
                "remaining work directly without redoing completed edits."
            ),
        },
        2,
    )


# ---------------------------------------------------------------------------
# CLI Helpers & Subcommands
# ---------------------------------------------------------------------------

def _read_prompt(args: argparse.Namespace) -> str:
    if getattr(args, "prompt", None):
        return str(args.prompt)
    if getattr(args, "prompt_file", None):
        return Path(args.prompt_file).read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise SystemExit("Error: provide --prompt, --prompt-file, or pipe prompt via stdin.")


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def cmd_run(args: argparse.Namespace) -> int:
    prompt = _read_prompt(args).strip()
    if not prompt:
        _emit_json({"status": "error", "ok": False, "error": "Empty prompt."})
        return 1
    payload, code = execute_with_handoff(
        prompt=prompt,
        cwd=Path(args.cwd),
        agent=args.agent,
        requested_model=args.model,
        session_id=None,
        files=args.file,
        title=args.title,
        timeout=args.timeout,
        no_fallback=args.no_fallback,
        ignore_cooldown=args.ignore_cooldown,
        worktree_name=args.worktree,
    )
    _emit_json(payload)
    return code


def cmd_resume(args: argparse.Namespace) -> int:
    prompt = _read_prompt(args).strip()
    if not prompt:
        _emit_json({"status": "error", "ok": False, "error": "Empty prompt."})
        return 1
    payload, code = execute_with_handoff(
        prompt=prompt,
        cwd=Path(args.cwd),
        agent=args.agent,
        requested_model=args.model,
        session_id=args.session,
        files=None,
        title=None,
        timeout=args.timeout,
        no_fallback=args.no_fallback,
        ignore_cooldown=args.ignore_cooldown,
        worktree_name=None,
    )
    _emit_json(payload)
    return code


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    avail = get_available_models()
    avail_set = set(avail) if avail is not None else None
    worker_ok = is_agy_worker_installed()
    now = time.time()

    model_rows: list[dict[str, Any]] = []
    for m in cfg.get("models", []):
        cooling, rem, entry = is_on_cooldown(m, now=now)
        model_rows.append(
            {
                "model": m,
                "available": (m in avail_set) if avail_set is not None else None,
                "on_cooldown": cooling,
                "remaining_sec": round(rem, 1),
                "strikes": entry.get("strikes", 0) if entry else 0,
                "reason": entry.get("reason", "") if entry else "",
            }
        )

    payload = {
        "agy_worker_installed": worker_ok,
        "default_agent": cfg.get("default_agent", "agy-worker"),
        "default_timeout_sec": cfg.get("default_timeout_sec", 300),
        "max_review_rounds": cfg.get("max_review_rounds", 2),
        "cooldown_store": str(get_cooldown_path()),
        "models": model_rows,
    }

    if args.human:
        print(f"agy-worker agent : {'INSTALLED' if worker_ok else 'MISSING'}")
        print(f"cooldown store   : {payload['cooldown_store']}")
        print(f"default timeout  : {payload['default_timeout_sec']}s")
        print("model ladder:")
        for i, row in enumerate(model_rows, start=1):
            avail_txt = "unknown" if row["available"] is None else ("yes" if row["available"] else "MISSING")
            if row["on_cooldown"]:
                mins = int((row["remaining_sec"] + 59) // 60)
                state = f"COOLDOWN ({mins}m left, strike {row['strikes']})"
            else:
                state = "ready"
            print(f"  {i}. {row['model']}  [available={avail_txt}]  [{state}]")
        return 0

    _emit_json(payload)
    return 0


def cmd_reset_cooldown(args: argparse.Namespace) -> int:
    if args.all:
        cleared = clear_all_cooldowns()
        _emit_json({"ok": True, "cleared": cleared, "scope": "all"})
        return 0
    if args.model:
        removed = clear_cooldown(args.model)
        _emit_json({"ok": True, "model": args.model, "removed": removed})
        return 0
    _emit_json({"ok": False, "error": "Specify --model <name> or --all."})
    return 1


def cmd_worktree_diff(args: argparse.Namespace) -> int:
    res = worktree_diff(Path(args.worktree_path), full=args.full)
    _emit_json(res)
    return 0 if res.get("ok") else 1


def cmd_worktree_merge(args: argparse.Namespace) -> int:
    res = worktree_merge(
        repo_dir=Path(args.repo),
        wt_path=Path(args.worktree_path),
        branch=args.branch,
        mode=args.mode,
        clean=args.clean,
    )
    _emit_json(res)
    return 0 if res.get("ok") else 1


def cmd_worktree_clean(args: argparse.Namespace) -> int:
    wt = Path(args.worktree_path) if args.worktree_path else None
    res = worktree_clean(Path(args.repo), wt_path=wt, branch=args.branch)
    _emit_json(res)
    return 0 if res.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="worker.py",
        description="OpenCode Boss-Worker CLI with seamless quota handoff and git worktree isolation.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Dispatch a new task to OpenCode worker.")
    p_run.add_argument("--cwd", default=".", help="Working directory (default: .)")
    p_run.add_argument("--agent", default="agy-worker", choices=["agy-worker", "explore"])
    p_run.add_argument("--model", default=None, help="Explicit primary model override")
    p_run.add_argument("--prompt", default=None, help="Task prompt text")
    p_run.add_argument("--prompt-file", default=None, help="Path to prompt file")
    p_run.add_argument("--file", action="append", default=None, help="Attach file (repeatable)")
    p_run.add_argument("--worktree", default=None, help="Create isolated git worktree with this name")
    p_run.add_argument("--title", default=None, help="Optional session title")
    p_run.add_argument("--timeout", type=int, default=None, help="Timeout per attempt in seconds")
    p_run.add_argument("--no-fallback", action="store_true", help="Disable cross-model fallback")
    p_run.add_argument("--ignore-cooldown", action="store_true", help="Ignore active model cooldowns")
    p_run.set_defaults(func=cmd_run)

    p_res = sub.add_parser("resume", help="Resume an existing OpenCode session with review feedback.")
    p_res.add_argument("--session", required=True, help="OpenCode session ID to resume")
    p_res.add_argument("--cwd", default=".", help="Working directory (default: .)")
    p_res.add_argument("--agent", default="agy-worker", choices=["agy-worker", "explore"])
    p_res.add_argument("--model", default=None, help="Explicit model override")
    p_res.add_argument("--prompt", default=None, help="Follow-up prompt text")
    p_res.add_argument("--prompt-file", default=None, help="Path to follow-up prompt file")
    p_res.add_argument("--timeout", type=int, default=None, help="Timeout per attempt in seconds")
    p_res.add_argument("--no-fallback", action="store_true", help="Disable cross-model fallback")
    p_res.add_argument("--ignore-cooldown", action="store_true", help="Ignore active model cooldowns")
    p_res.set_defaults(func=cmd_resume)

    p_st = sub.add_parser("status", help="Show model ladder availability and cooldown state.")
    p_st.add_argument("--human", action="store_true", help="Human-readable table output")
    p_st.set_defaults(func=cmd_status)

    p_rc = sub.add_parser("reset-cooldown", help="Clear stored model cooldowns.")
    p_rc.add_argument("--model", default=None, help="Specific model to clear")
    p_rc.add_argument("--all", action="store_true", help="Clear all cooldown entries")
    p_rc.set_defaults(func=cmd_reset_cooldown)

    p_wd = sub.add_parser("worktree-diff", help="Inspect git status/diff inside a worker worktree.")
    p_wd.add_argument("--worktree-path", required=True, help="Path to worker worktree")
    p_wd.add_argument("--full", action="store_true", help="Include full unified diff")
    p_wd.set_defaults(func=cmd_worktree_diff)

    p_wm = sub.add_parser("worktree-merge", help="Merge worker worktree changes back into main repo.")
    p_wm.add_argument("--repo", default=".", help="Main git repo path (default: .)")
    p_wm.add_argument("--worktree-path", required=True, help="Path to worker worktree")
    p_wm.add_argument("--branch", default=None, help="Worker branch name (auto-detected if omitted)")
    p_wm.add_argument("--mode", choices=["squash", "merge"], default="squash")
    p_wm.add_argument("--clean", action="store_true", help="Remove worktree & temp branch after merge")
    p_wm.set_defaults(func=cmd_worktree_merge)

    p_wc = sub.add_parser("worktree-clean", help="Safely remove worker worktree and temp branch.")
    p_wc.add_argument("--repo", default=".", help="Main git repo path (default: .)")
    p_wc.add_argument("--worktree-path", default=None, help="Path to worker worktree")
    p_wc.add_argument("--branch", default=None, help="Worker branch name (auto-detected if omitted)")
    p_wc.set_defaults(func=cmd_worktree_clean)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
