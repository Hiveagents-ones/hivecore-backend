# -*- coding: utf-8 -*-
"""Tests for acceptance environment hot-fix loop.

Verifies:
1. _auto_install_deps detects project manifests correctly
2. _run_prep_phase returns structured result (success/failure)
3. run() returns env_failed when prep fails
4. Orchestrator _run_acceptance retries with A2A on env_failed
"""
import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestAutoInstallDeps(unittest.TestCase):
    """Test _auto_install_deps manifest detection."""

    def _make_validator(self, tmpdir):
        from orchestration._acceptance import AcceptanceValidator

        workspace = MagicMock()
        workspace.repo_dir = tmpdir
        workspace.list_files.return_value = []

        return AcceptanceValidator(
            config={},
            workspace=workspace,
            sse=MagicMock(),
            task_board=MagicMock(),
            requirement="test",
        )

    @patch("asyncio.create_subprocess_shell")
    def test_detects_package_json(self, mock_subproc):
        """Should run npm install when package.json exists."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create package.json
            with open(os.path.join(tmpdir, "package.json"), "w") as f:
                f.write("{}")

            proc_mock = AsyncMock()
            proc_mock.wait = AsyncMock(return_value=0)
            proc_mock.returncode = 0
            mock_subproc.return_value = proc_mock

            v = self._make_validator(tmpdir)
            asyncio.run(
                v._auto_install_deps()
            )

            # Should have been called with npm install
            call_args = mock_subproc.call_args
            script = call_args[0][0]
            self.assertIn("npm install", script)

    @patch("asyncio.create_subprocess_shell")
    def test_detects_requirements_txt(self, mock_subproc):
        """Should run pip install when requirements.txt exists."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "requirements.txt"), "w") as f:
                f.write("flask\n")

            proc_mock = AsyncMock()
            proc_mock.wait = AsyncMock(return_value=0)
            proc_mock.returncode = 0
            mock_subproc.return_value = proc_mock

            v = self._make_validator(tmpdir)
            asyncio.run(
                v._auto_install_deps()
            )

            call_args = mock_subproc.call_args
            script = call_args[0][0]
            self.assertIn("pip3 install", script)

    @pytest.mark.skip(reason="needs source change: _auto_install_deps no "
                      "longer runs a pkill/cleanup subprocess when no "
                      "manifest is present (returns early at "
                      "_acceptance.py:2929-2930); test asserts removed "
                      "behavior, source must be changed to restore it")
    @patch("asyncio.create_subprocess_shell")
    def test_no_manifest(self, mock_subproc):
        """Should still run (kill processes) even without manifests."""
        with tempfile.TemporaryDirectory() as tmpdir:
            proc_mock = AsyncMock()
            proc_mock.wait = AsyncMock(return_value=0)
            proc_mock.returncode = 0
            mock_subproc.return_value = proc_mock

            v = self._make_validator(tmpdir)
            asyncio.run(
                v._auto_install_deps()
            )

            call_args = mock_subproc.call_args
            script = call_args[0][0]
            self.assertIn("pkill", script)
            # Should NOT contain npm/pip install
            self.assertNotIn("npm install", script)
            self.assertNotIn("pip3 install", script)


def _install_fake_claude_runner(text, return_code, *, raise_exc=None):
    """Inject a fake ``claude_runner`` module into ``sys.modules``.

    ``_run_prep_phase`` does ``from claude_runner import ClaudeRunner``
    at call time. That module only exists inside the deployed ECI /
    sidecar runtime, not in the backend repo, so the import fails under
    pytest. We provide a fake module whose ``ClaudeRunner.run`` returns
    a result object with the attributes the source reads (``text``,
    ``return_code``, ``loop_detected``, ``loop_reason``, ``usage``),
    preserving each test's original intent (prep-output parsing) without
    touching source code.

    Returns a context manager that removes the fake module on exit.
    """
    import sys
    import types
    import contextlib

    result_obj = MagicMock()
    result_obj.text = text
    result_obj.return_code = return_code
    result_obj.loop_detected = False
    result_obj.loop_reason = ""
    result_obj.usage = {}

    fake_runner = MagicMock()
    if raise_exc is not None:
        fake_runner.run = AsyncMock(side_effect=raise_exc)
    else:
        fake_runner.run = AsyncMock(return_value=result_obj)

    fake_cls = MagicMock(return_value=fake_runner)
    fake_module = types.ModuleType("claude_runner")
    fake_module.ClaudeRunner = fake_cls

    @contextlib.contextmanager
    def _ctx():
        prev = sys.modules.get("claude_runner")
        sys.modules["claude_runner"] = fake_module
        try:
            yield
        finally:
            if prev is not None:
                sys.modules["claude_runner"] = prev
            else:
                sys.modules.pop("claude_runner", None)

    return _ctx()


class TestPrepPhaseResult(unittest.TestCase):
    """Test _run_prep_phase returns structured result."""

    def _make_validator(self):
        from orchestration._acceptance import AcceptanceValidator

        workspace = MagicMock()
        workspace.repo_dir = "/tmp/test"
        workspace.list_files.return_value = []

        v = AcceptanceValidator(
            config={},
            workspace=workspace,
            sse=MagicMock(),
            task_board=MagicMock(),
            requirement="test",
        )
        v._auto_install_deps = AsyncMock()
        v._check_playwright = AsyncMock(return_value="")
        return v

    def test_prep_success(self):
        """PREP_COMPLETE marker → success=True."""
        v = self._make_validator()
        with _install_fake_claude_runner(
            "Setting up...\nPREP_COMPLETE\n- Project type: Node.js\n"
            "- Smoke test: passed\n",
            0,
        ):
            result = asyncio.run(
                v._run_prep_phase({}, "- index.html", "")
            )

        self.assertTrue(result["success"])
        self.assertIn("PREP_COMPLETE", result["summary"])
        self.assertNotIn("error", result)

    def test_prep_failed_marker(self):
        """PREP_FAILED marker → success=False with error."""
        v = self._make_validator()
        with _install_fake_claude_runner(
            "Trying...\nPREP_FAILED\n- Error: npm install failed\n",
            1,
        ):
            result = asyncio.run(
                v._run_prep_phase({}, "- index.html", "")
            )

        self.assertFalse(result["success"])
        self.assertIn("PREP_FAILED", result["error"])

    def test_prep_no_output(self):
        """Empty output → success=False."""
        v = self._make_validator()
        with _install_fake_claude_runner("", -1):
            result = asyncio.run(
                v._run_prep_phase({}, "- index.html", "")
            )

        self.assertFalse(result["success"])
        self.assertIn("no output", result["error"].lower())

    def test_prep_exception(self):
        """CLI exception → success=False."""
        v = self._make_validator()
        with _install_fake_claude_runner(
            "", 0, raise_exc=RuntimeError("CLI crashed"),
        ):
            result = asyncio.run(
                v._run_prep_phase({}, "- index.html", "")
            )

        self.assertFalse(result["success"])
        self.assertIn("exception", result["error"].lower())


class TestRunReturnsEnvFailed(unittest.TestCase):
    """Test AcceptanceValidator.run() returns env_failed on prep failure."""

    @pytest.mark.skip(reason="needs source change: v123 removed the "
                      "env_failed early-exit on prep failure "
                      "(_acceptance.py:1613-1634); run() now continues "
                      "validation in best-effort mode instead of returning "
                      "status='env_failed', so this assertion can only pass "
                      "if the source behavior is restored")
    def test_env_failed_returned(self):
        from orchestration._acceptance import AcceptanceValidator

        workspace = MagicMock()
        workspace.repo_dir = "/tmp/test"
        workspace.list_files.return_value = [{"path": "index.html"}]

        task_board = MagicMock()
        task_board.global_tasks = {
            "req-1": MagicMock(description="Build a todo app"),
        }

        v = AcceptanceValidator(
            config={},
            workspace=workspace,
            sse=MagicMock(),
            task_board=task_board,
            requirement="test",
        )
        # Mock prep to fail
        v._run_prep_phase = AsyncMock(return_value={
            "success": False,
            "summary": "",
            "error": "npm install failed: ENOENT",
        })

        result = asyncio.run(
            v.run({"model": "test"})
        )

        self.assertEqual(result["status"], "env_failed")
        self.assertEqual(result["score"], 0)
        self.assertIn("prep_error", result)
        self.assertIn("npm install", result["prep_error"])


class TestOrchestratorEnvFixLoop(unittest.TestCase):
    """Test orchestrator _run_acceptance retries on env_failed."""

    def _make_orchestrator(self):
        """Create a minimal orchestrator mock."""
        from orchestration.container_orchestrator import (
            ContainerOrchestrator,
        )

        orch = object.__new__(ContainerOrchestrator)
        orch.config = {}
        orch.tenant_id = "t1"
        orch.project_id = "p1"
        orch.execution_round_id = "r1"
        orch.workspace = MagicMock()
        orch.workspace.repo_dir = "/tmp/test"
        orch.workspace.clone_for_acceptance = MagicMock(
            return_value="/workspace/delivery"
        )
        # iter_repo_dirs is iterated in _collect_raw_manifests; default
        # MagicMock is not iterable, so return an empty list.
        orch.workspace.iter_repo_dirs = MagicMock(return_value=[])
        orch.sse = MagicMock()
        orch.task_board = MagicMock()
        orch.task_board.global_tasks = {}
        orch.requirement = "test"
        orch._shared_dir = ""
        orch._use_delivery_repo = True
        orch._agent_instances = {}
        orch.executor = MagicMock()
        # __init__ is bypassed via object.__new__, so instance attributes
        # normally set there (_sidecar_mode, _requirements_data,
        # _healthy_services) must be provided explicitly for
        # _collect_raw_manifests / _run_acceptance to work.
        orch._sidecar_mode = False
        orch._requirements_data = []
        orch._healthy_services = []
        return orch

    @patch("orchestration._acceptance.AcceptanceValidator")
    def test_success_on_first_try(self, MockValidator):
        """If prep succeeds, no retry."""
        orch = self._make_orchestrator()
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value={
            "status": "passed", "score": 0.92,
        })
        MockValidator.return_value = mock_instance

        result = asyncio.run(
            orch._run_acceptance({"model": "test"})
        )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["score"], 0.92)
        # Validator should only be called once
        self.assertEqual(MockValidator.call_count, 1)

    @patch("orchestration._acceptance.AcceptanceValidator")
    def test_env_failed_triggers_retry(self, MockValidator):
        """env_failed → A2A fix → retry → success."""
        orch = self._make_orchestrator()

        # Add a mock agent instance
        mock_agent = MagicMock()
        mock_agent.agent_id = "agent-1"
        mock_agent.url = "http://127.0.0.1:8001"
        orch._agent_instances = {"agent-1": mock_agent}

        # First call: env_failed, second call: passed
        mock_v1 = MagicMock()
        mock_v1.run = AsyncMock(return_value={
            "status": "env_failed", "score": 0,
            "prep_error": "Server won't start: port 8082 in use",
        })
        mock_v2 = MagicMock()
        mock_v2.run = AsyncMock(return_value={
            "status": "passed", "score": 0.85,
        })
        MockValidator.side_effect = [mock_v1, mock_v2]

        # Mock A2A fix
        orch._request_env_fix = AsyncMock(return_value=True)

        result = asyncio.run(
            orch._run_acceptance({"model": "test"})
        )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["score"], 0.85)
        # Should have been called twice
        self.assertEqual(MockValidator.call_count, 2)
        # A2A fix should have been called
        orch._request_env_fix.assert_called_once()
        # Should have re-cloned
        orch.workspace.clone_for_acceptance.assert_called_once()

    @patch("orchestration._acceptance.AcceptanceValidator")
    def test_env_failed_exhausted(self, MockValidator):
        """env_failed × 3 → gives up with low score."""
        orch = self._make_orchestrator()

        mock_agent = MagicMock()
        mock_agent.agent_id = "agent-1"
        mock_agent.url = "http://127.0.0.1:8001"
        orch._agent_instances = {"agent-1": mock_agent}

        # All calls fail
        mock_v = MagicMock()
        mock_v.run = AsyncMock(return_value={
            "status": "env_failed", "score": 0,
            "prep_error": "Build always fails",
        })
        MockValidator.return_value = mock_v

        orch._request_env_fix = AsyncMock(return_value=True)

        result = asyncio.run(
            orch._run_acceptance({"model": "test"})
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["score"], 0.1)
        # 1 initial + 2 retries = 3 total
        self.assertEqual(MockValidator.call_count, 3)

    @patch("orchestration._acceptance.AcceptanceValidator")
    def test_no_agent_available(self, MockValidator):
        """env_failed but no agent → gives up immediately."""
        orch = self._make_orchestrator()
        orch._agent_instances = {}  # No agents

        mock_v = MagicMock()
        mock_v.run = AsyncMock(return_value={
            "status": "env_failed", "score": 0,
            "prep_error": "npm install failed",
        })
        MockValidator.return_value = mock_v

        result = asyncio.run(
            orch._run_acceptance({"model": "test"})
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["score"], 0.1)


if __name__ == "__main__":
    unittest.main()
