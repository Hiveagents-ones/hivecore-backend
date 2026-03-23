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
            asyncio.get_event_loop().run_until_complete(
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
            asyncio.get_event_loop().run_until_complete(
                v._auto_install_deps()
            )

            call_args = mock_subproc.call_args
            script = call_args[0][0]
            self.assertIn("pip3 install", script)

    @patch("asyncio.create_subprocess_shell")
    def test_no_manifest(self, mock_subproc):
        """Should still run (kill processes) even without manifests."""
        with tempfile.TemporaryDirectory() as tmpdir:
            proc_mock = AsyncMock()
            proc_mock.wait = AsyncMock(return_value=0)
            proc_mock.returncode = 0
            mock_subproc.return_value = proc_mock

            v = self._make_validator(tmpdir)
            asyncio.get_event_loop().run_until_complete(
                v._auto_install_deps()
            )

            call_args = mock_subproc.call_args
            script = call_args[0][0]
            self.assertIn("pkill", script)
            # Should NOT contain npm/pip install
            self.assertNotIn("npm install", script)
            self.assertNotIn("pip3 install", script)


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
        return v

    def test_prep_success(self):
        """PREP_COMPLETE marker → success=True."""
        v = self._make_validator()
        v._run_claude_cli = AsyncMock(return_value=(
            "Setting up...\nPREP_COMPLETE\n- Project type: Node.js\n"
            "- Smoke test: passed\n",
            0,
        ))

        result = asyncio.get_event_loop().run_until_complete(
            v._run_prep_phase({}, "- index.html", "")
        )

        self.assertTrue(result["success"])
        self.assertIn("PREP_COMPLETE", result["summary"])
        self.assertNotIn("error", result)

    def test_prep_failed_marker(self):
        """PREP_FAILED marker → success=False with error."""
        v = self._make_validator()
        v._run_claude_cli = AsyncMock(return_value=(
            "Trying...\nPREP_FAILED\n- Error: npm install failed\n",
            1,
        ))

        result = asyncio.get_event_loop().run_until_complete(
            v._run_prep_phase({}, "- index.html", "")
        )

        self.assertFalse(result["success"])
        self.assertIn("PREP_FAILED", result["error"])

    def test_prep_no_output(self):
        """Empty output → success=False."""
        v = self._make_validator()
        v._run_claude_cli = AsyncMock(return_value=("", -1))

        result = asyncio.get_event_loop().run_until_complete(
            v._run_prep_phase({}, "- index.html", "")
        )

        self.assertFalse(result["success"])
        self.assertIn("no output", result["error"].lower())

    def test_prep_exception(self):
        """CLI exception → success=False."""
        v = self._make_validator()
        v._run_claude_cli = AsyncMock(
            side_effect=RuntimeError("CLI crashed")
        )

        result = asyncio.get_event_loop().run_until_complete(
            v._run_prep_phase({}, "- index.html", "")
        )

        self.assertFalse(result["success"])
        self.assertIn("exception", result["error"].lower())


class TestRunReturnsEnvFailed(unittest.TestCase):
    """Test AcceptanceValidator.run() returns env_failed on prep failure."""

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

        result = asyncio.get_event_loop().run_until_complete(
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
        orch.sse = MagicMock()
        orch.task_board = MagicMock()
        orch.task_board.global_tasks = {}
        orch.requirement = "test"
        orch._shared_dir = ""
        orch._use_delivery_repo = True
        orch._agent_instances = {}
        orch.executor = MagicMock()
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

        result = asyncio.get_event_loop().run_until_complete(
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

        result = asyncio.get_event_loop().run_until_complete(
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

        result = asyncio.get_event_loop().run_until_complete(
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

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_acceptance({"model": "test"})
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["score"], 0.1)


if __name__ == "__main__":
    unittest.main()
