#!/usr/bin/env python3
"""Offline unit and mock test suite for scripts/worker.py (stdlib only, zero quota used)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import worker  # noqa: E402


def _make_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(path), check=True, capture_output=True)
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)


class TestNdjsonParser(unittest.TestCase):
    def test_parses_v2_stream_and_aggregates_tokens(self) -> None:
        raw = "\n".join(
            [
                "non-json noise line",
                json.dumps({"type": "step_start", "sessionID": "ses_abc123", "part": {"type": "step-start"}}),
                json.dumps(
                    {
                        "type": "text",
                        "sessionID": "ses_abc123",
                        "part": {"type": "text", "text": "Part 1"},
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "sessionID": "ses_abc123",
                        "part": {
                            "type": "step-finish",
                            "reason": "tool_calls",
                            "cost": 0,
                            "tokens": {"input": 100, "output": 20, "reasoning": 5, "cache": {"read": 10, "write": 2}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "text",
                        "sessionID": "ses_abc123",
                        "part": {"type": "text", "text": "Done."},
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "sessionID": "ses_abc123",
                        "part": {
                            "type": "step-finish",
                            "reason": "stop",
                            "cost": 0.001,
                            "tokens": {"input": 50, "output": 10, "reasoning": 0, "cache": {"read": 40, "write": 0}},
                        },
                    }
                ),
            ]
        )
        parsed = worker.parse_ndjson(raw)
        self.assertEqual(parsed["session_id"], "ses_abc123")
        self.assertEqual(parsed["summary"], "Part 1\nDone.")
        self.assertEqual(parsed["tokens"]["input"], 150)
        self.assertEqual(parsed["tokens"]["output"], 30)
        self.assertEqual(parsed["tokens"]["reasoning"], 5)
        self.assertEqual(parsed["tokens"]["cache_read"], 50)
        self.assertEqual(parsed["tokens"]["cache_write"], 2)
        self.assertAlmostEqual(parsed["cost"], 0.001)
        self.assertEqual(parsed["finish_reasons"], ["tool_calls", "stop"])
        self.assertEqual(parsed["errors"], [])

    def test_extracts_error_event_and_retry_after_ms(self) -> None:
        raw = json.dumps(
            {
                "type": "error",
                "sessionID": "ses_err1",
                "error": {"name": "FreeUsageLimitError", "message": "Rate limit exceeded", "retryAfterMs": 120000},
            }
        )
        parsed = worker.parse_ndjson(raw)
        self.assertEqual(parsed["session_id"], "ses_err1")
        self.assertEqual(parsed["retry_after_ms"], 120000)
        self.assertEqual(len(parsed["errors"]), 1)
        self.assertTrue(worker.is_rate_limit_or_quota("", 1, parsed))
        self.assertTrue(worker.is_gateway_free_limit("", parsed))


class TestRateLimitClassifier(unittest.TestCase):
    def test_detects_rate_limits_and_ignores_coding_errors(self) -> None:
        self.assertTrue(worker.is_rate_limit_or_quota("HTTP 429 Too Many Requests", 1))
        self.assertTrue(worker.is_rate_limit_or_quota("FreeUsageLimitError: limit reached", 1))
        self.assertTrue(worker.is_rate_limit_or_quota("Model overloaded, please retry", 1))
        self.assertTrue(worker.is_rate_limit_or_quota("503 Service temporarily unavailable", 1))
        self.assertFalse(worker.is_rate_limit_or_quota("SyntaxError: invalid syntax in foo.py", 1))
        self.assertFalse(worker.is_rate_limit_or_quota("AssertionError: 1 != 2", 1))
        self.assertFalse(worker.is_rate_limit_or_quota("Mentioning 429 in docs is fine", 0))


class TestCooldownStore(unittest.TestCase):
    def test_retry_after_ms_and_exponential_backoff(self) -> None:
        cfg = {
            "cooldown": {
                "initial_sec": 900,
                "backoff_multiplier": 4,
                "max_sec": 10800,
            }
        }
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "cooldowns.json"
            t0 = 1000000.0

            # Explicit retryAfterMs honored
            e0 = worker.record_cooldown("m0", "429", retry_after_ms=180000, config=cfg, now=t0, path=cp)
            self.assertEqual(e0["duration_sec"], 180.0)
            cooling, rem, _ = worker.is_on_cooldown("m0", now=t0 + 60, path=cp)
            self.assertTrue(cooling)
            self.assertAlmostEqual(rem, 120.0)

            # Strike 1 -> 900s (15m)
            e1 = worker.record_cooldown("m1", "rate limit", config=cfg, now=t0, path=cp)
            self.assertEqual(e1["strikes"], 1)
            self.assertEqual(e1["duration_sec"], 900.0)

            # Strike 2 -> 3600s (60m)
            e2 = worker.record_cooldown("m1", "rate limit again", config=cfg, now=t0 + 1000, path=cp)
            self.assertEqual(e2["strikes"], 2)
            self.assertEqual(e2["duration_sec"], 3600.0)

            # Strike 3 -> capped at 10800s (3h)
            e3 = worker.record_cooldown("m1", "rate limit 3", config=cfg, now=t0 + 5000, path=cp)
            self.assertEqual(e3["strikes"], 3)
            self.assertEqual(e3["duration_sec"], 10800.0)

            # Clear removes entry
            self.assertTrue(worker.clear_cooldown("m1", path=cp))
            cooling, _, _ = worker.is_on_cooldown("m1", now=t0 + 5001, path=cp)
            self.assertFalse(cooling)

            # Clear all
            self.assertEqual(worker.clear_all_cooldowns(path=cp), 1)
            self.assertEqual(worker.load_cooldowns(path=cp), {})


class TestHandoffOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = {
            "models": [
                "opencode/deepseek-v4.1-flash-free",
                "opencode/flint-v1.1-free",
                "opencode/nemotron-3.5-super-vl-free",
            ],
            "default_agent": "agy-worker",
            "default_timeout_sec": 60,
            "cooldown": {
                "initial_sec": 900,
                "backoff_multiplier": 4,
                "max_sec": 10800,
                "gateway_limit_consecutive_failures": 2,
            },
        }

    def test_cross_model_mid_session_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _make_git_repo(repo)
            cp = Path(td) / "cooldowns.json"
            calls: list[list[str]] = []

            def fake_runner(cmd: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
                calls.append(cmd)
                if len(calls) == 1:
                    out = "\n".join(
                        [
                            json.dumps({"type": "step_start", "sessionID": "ses_mock123", "part": {}}),
                            json.dumps(
                                {
                                    "type": "text",
                                    "sessionID": "ses_mock123",
                                    "part": {"type": "text", "text": "Edited first file..."},
                                }
                            ),
                            json.dumps(
                                {
                                    "type": "error",
                                    "sessionID": "ses_mock123",
                                    "error": "FreeUsageLimitError: 429 rate limit exceeded",
                                }
                            ),
                        ]
                    )
                    return subprocess.CompletedProcess(cmd, 1, stdout=out, stderr="")
                out = "\n".join(
                    [
                        json.dumps({"type": "step_start", "sessionID": "ses_mock123", "part": {}}),
                        json.dumps(
                            {
                                "type": "text",
                                "sessionID": "ses_mock123",
                                "part": {"type": "text", "text": "Finished remaining work."},
                            }
                        ),
                        json.dumps(
                            {
                                "type": "step_finish",
                                "sessionID": "ses_mock123",
                                "part": {"reason": "stop", "cost": 0, "tokens": {"input": 10, "output": 5}},
                            }
                        ),
                    ]
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

            payload, code = worker.execute_with_handoff(
                prompt="Implement feature X",
                cwd=repo,
                config=self.cfg,
                cooldown_path=cp,
                available_models=self.cfg["models"],
                runner=fake_runner,
            )

            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "ok")
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["handoff_occurred"])
            self.assertEqual(payload["model_used"], "opencode/flint-v1.1-free")
            self.assertEqual(payload["session_id"], "ses_mock123")
            self.assertEqual(len(calls), 2)

            # Second call MUST resume the SAME session with continuation prompt.
            self.assertIn("--session", calls[1])
            self.assertIn("ses_mock123", calls[1])
            self.assertIn("opencode/flint-v1.1-free", calls[1])
            self.assertIn("previous model hit a rate/quota limit", calls[1][-1])

            # DeepSeek should be on cooldown; Flint should NOT be.
            self.assertTrue(worker.is_on_cooldown("opencode/deepseek-v4.1-flash-free", path=cp)[0])
            self.assertFalse(worker.is_on_cooldown("opencode/flint-v1.1-free", path=cp)[0])

    def test_gateway_limit_short_circuits_to_boss_handoff_package(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _make_git_repo(repo)
            cp = Path(td) / "cooldowns.json"
            calls: list[list[str]] = []

            def fake_runner(cmd: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
                calls.append(cmd)
                if len(calls) == 1:
                    # Simulate partial edit before hitting 429
                    (cwd / "app.py").write_text("VALUE = 2  # half done\n", encoding="utf-8")
                    out = json.dumps({"type": "step_start", "sessionID": "ses_gw99", "part": {}})
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout=out, stderr="429 FreeUsageLimitError: Free usage limit reached"
                    )
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="429 FreeUsageLimitError: Free usage limit reached"
                )

            payload, code = worker.execute_with_handoff(
                prompt="Refactor app.py",
                cwd=repo,
                config=self.cfg,
                cooldown_path=cp,
                available_models=self.cfg["models"],
                runner=fake_runner,
            )

            self.assertEqual(code, 2)
            self.assertEqual(payload["status"], "quota_handoff")
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["gateway_limit_suspected"])
            self.assertEqual(payload["session_id"], "ses_gw99")
            # 3rd model MUST be skipped due to gateway-wide short-circuit after 2 failures.
            self.assertEqual(len(calls), 2)
            self.assertIn("app.py", payload["git_status"])
            self.assertIn("app.py", payload["git_diff_stat"])


class TestWorktreeLifecycle(unittest.TestCase):
    def test_create_diff_squash_merge_and_clean(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "main-repo"
            wt_base = Path(td) / "wts"
            _make_git_repo(repo)
            old_env = os.environ.get("OPENCODE_WORKER_WORKTREE_DIR")
            os.environ["OPENCODE_WORKER_WORKTREE_DIR"] = str(wt_base)
            try:
                wt_path, branch = worker.create_worktree(repo, "feat-math")
                self.assertTrue(wt_path.exists())
                self.assertTrue(branch.startswith("agy-worker/feat-math-"))

                # Edit tracked file & add untracked file inside worktree
                (wt_path / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
                (wt_path / "helper.py").write_text("def hi(): return 'ok'\n", encoding="utf-8")

                # Main repo must stay clean
                self.assertEqual(worker.get_git_snapshot(repo)["git_status"], "")

                diff_res = worker.worktree_diff(wt_path, full=True)
                self.assertTrue(diff_res["ok"])
                self.assertIn("helper.py", diff_res["untracked_files"])
                self.assertIn("VALUE = 42", diff_res["git_diff"])

                # Merge (squash) and clean
                mg_res = worker.worktree_merge(repo, wt_path, mode="squash", clean=True)
                self.assertTrue(mg_res["ok"])
                self.assertTrue(mg_res["auto_committed_in_worktree"])
                self.assertTrue(mg_res["cleaned"]["ok"])

                # Changes are now in main repo and worktree/branch are gone
                self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")
                self.assertTrue((repo / "helper.py").is_file())
                self.assertFalse(wt_path.exists())
                br_list = subprocess.run(
                    ["git", "branch", "--list", "agy-worker/*"],
                    cwd=str(repo),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertEqual(br_list, "")

                # Safety guard: refusing to delete protected branch
                refuse = worker.worktree_clean(repo, branch="main")
                self.assertFalse(refuse["ok"])
            finally:
                if old_env is None:
                    os.environ.pop("OPENCODE_WORKER_WORKTREE_DIR", None)
                else:
                    os.environ["OPENCODE_WORKER_WORKTREE_DIR"] = old_env


if __name__ == "__main__":
    unittest.main()
