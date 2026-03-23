# -*- coding: utf-8 -*-
"""Tests for Phase D.5: Self-Test.

Verifies:
1. Self-test prompt construction
2. Output parsing (URL extraction, failure extraction)
3. Self-test flow in orchestrator (success, failure, fallback)
4. AcceptanceValidator with service_url (skip prep, inject in prompt)
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_orchestrator():
    """Create a minimal ContainerOrchestrator for testing."""
    from orchestration.container_orchestrator import ContainerOrchestrator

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
    orch.requirement = "做一个待办事项管理应用"
    orch._shared_dir = ""
    orch._use_delivery_repo = True
    orch._agent_instances = {}
    orch.executor = MagicMock()
    return orch


def _make_validator(service_url=None):
    from orchestration._acceptance import AcceptanceValidator

    workspace = MagicMock()
    workspace.repo_dir = "/tmp/test"
    workspace.list_files.return_value = [{"path": "index.html"}]

    task_board = MagicMock()
    task_board.global_tasks = {
        "req-1": MagicMock(description="Task list page"),
    }

    return AcceptanceValidator(
        config={},
        workspace=workspace,
        sse=MagicMock(),
        task_board=task_board,
        requirement="Build a todo app",
        service_url=service_url,
    )


# ---------------------------------------------------------------------------
# URL Parsing
# ---------------------------------------------------------------------------

class TestParseURL(unittest.TestCase):
    """Test _parse_self_test_url and _parse_self_test_failure."""

    def _parse_url(self, text):
        from orchestration.container_orchestrator import ContainerOrchestrator
        return ContainerOrchestrator._parse_self_test_url(text)

    def _parse_failure(self, text):
        from orchestration.container_orchestrator import ContainerOrchestrator
        return ContainerOrchestrator._parse_self_test_failure(text)

    def test_url_standard(self):
        self.assertEqual(
            self._parse_url("setup done\nSELF_TEST_COMPLETE: http://localhost:3000\nok"),
            "http://localhost:3000",
        )

    def test_url_with_path(self):
        self.assertEqual(
            self._parse_url("SELF_TEST_COMPLETE: http://localhost:8080/api"),
            "http://localhost:8080/api",
        )

    def test_url_https(self):
        self.assertEqual(
            self._parse_url("SELF_TEST_COMPLETE: https://localhost:443"),
            "https://localhost:443",
        )

    def test_url_trailing_punctuation(self):
        self.assertEqual(
            self._parse_url("SELF_TEST_COMPLETE: http://localhost:5000."),
            "http://localhost:5000",
        )

    def test_url_not_found(self):
        self.assertIsNone(self._parse_url("some random output"))

    def test_url_failed_marker(self):
        self.assertIsNone(
            self._parse_url("SELF_TEST_FAILED: npm start crashed")
        )

    def test_failure_standard(self):
        self.assertEqual(
            self._parse_failure("SELF_TEST_FAILED: Cannot start server"),
            "Cannot start server",
        )

    def test_failure_no_marker(self):
        result = self._parse_failure("error error error")
        self.assertIn("error", result)

    def test_failure_empty(self):
        self.assertEqual(self._parse_failure(""), "Unknown failure")


# ---------------------------------------------------------------------------
# Self-Test Prompt
# ---------------------------------------------------------------------------

class TestSelfTestPrompt(unittest.TestCase):
    def test_prompt_content(self):
        orch = _make_orchestrator()
        prompt = orch._build_self_test_prompt()
        self.assertIn("git pull origin main", prompt)
        self.assertIn("npm install", prompt)
        self.assertIn("SELF_TEST_COMPLETE", prompt)
        self.assertIn("SELF_TEST_FAILED", prompt)
        self.assertIn("Do NOT stop the service", prompt)


# ---------------------------------------------------------------------------
# Self-Test Flow
# ---------------------------------------------------------------------------

class TestSelfTestFlow(unittest.TestCase):

    def test_no_agent_returns_none(self):
        orch = _make_orchestrator()
        orch._agent_instances = {}

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_self_test({"model": "test"})
        )
        self.assertIsNone(result)

    def test_mcp_only_returns_none(self):
        orch = _make_orchestrator()
        mock_mcp = MagicMock()
        mock_mcp.agent_id = "mcp-agent"
        orch._agent_instances = {"mcp-agent": mock_mcp}

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_self_test({"model": "test"})
        )
        self.assertIsNone(result)

    def test_success_returns_url(self):
        orch = _make_orchestrator()
        agent = MagicMock()
        agent.agent_id = "agent-1"
        agent.url = "http://127.0.0.1:8001"
        agent.role = "frontend"
        orch._agent_instances = {"agent-1": agent}

        orch.executor.execute_node = AsyncMock(return_value={
            "success": True,
            "output_text": "Done\nSELF_TEST_COMPLETE: http://localhost:3000\n",
        })

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_self_test({"model": "test"})
        )
        self.assertEqual(result, "http://localhost:3000")

    def test_failure_returns_none(self):
        orch = _make_orchestrator()
        agent = MagicMock()
        agent.agent_id = "agent-1"
        agent.url = "http://127.0.0.1:8001"
        agent.role = "frontend"
        orch._agent_instances = {"agent-1": agent}

        orch.executor.execute_node = AsyncMock(return_value={
            "success": True,
            "output_text": "SELF_TEST_FAILED: port 8080 in use",
        })

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_self_test({"model": "test"})
        )
        self.assertIsNone(result)

    def test_agent_error_returns_none(self):
        orch = _make_orchestrator()
        agent = MagicMock()
        agent.agent_id = "agent-1"
        agent.url = "http://127.0.0.1:8001"
        agent.role = "frontend"
        orch._agent_instances = {"agent-1": agent}

        orch.executor.execute_node = AsyncMock(return_value={
            "success": False,
            "error": "A2A connection refused",
            "output_text": "",
        })

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_self_test({"model": "test"})
        )
        self.assertIsNone(result)

    def test_exception_returns_none(self):
        orch = _make_orchestrator()
        agent = MagicMock()
        agent.agent_id = "agent-1"
        agent.url = "http://127.0.0.1:8001"
        agent.role = "frontend"
        orch._agent_instances = {"agent-1": agent}

        orch.executor.execute_node = AsyncMock(
            side_effect=RuntimeError("boom")
        )

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_self_test({"model": "test"})
        )
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# AcceptanceValidator with service_url
# ---------------------------------------------------------------------------

class TestAcceptanceWithServiceURL(unittest.TestCase):

    def test_skip_prep_with_service_url(self):
        """When service_url is set, prep phase should be skipped."""
        v = _make_validator(service_url="http://localhost:3000")
        v._run_prep_phase = AsyncMock()
        v._run_validation_phase = AsyncMock(return_value="validation text")
        v._score_acceptance = MagicMock(return_value={
            "status": "passed", "score": 0.9,
        })
        v._upload_report = MagicMock(return_value=None)

        result = asyncio.get_event_loop().run_until_complete(
            v.run({"model": "test"})
        )

        # Prep should NOT have been called
        v._run_prep_phase.assert_not_called()
        # Validation should have been called
        v._run_validation_phase.assert_called_once()

    def test_runs_prep_without_service_url(self):
        """When no service_url, normal prep flow."""
        v = _make_validator(service_url=None)
        v._run_prep_phase = AsyncMock(return_value={
            "success": True, "summary": "PREP_COMPLETE",
        })
        v._run_validation_phase = AsyncMock(return_value="validation text")
        v._score_acceptance = MagicMock(return_value={
            "status": "passed", "score": 0.85,
        })
        v._upload_report = MagicMock(return_value=None)

        result = asyncio.get_event_loop().run_until_complete(
            v.run({"model": "test"})
        )

        v._run_prep_phase.assert_called_once()
        v._run_validation_phase.assert_called_once()

    def test_service_url_in_validation_prompt(self):
        """Validation prompt should include the service URL."""
        v = _make_validator(service_url="http://localhost:8080")

        # Capture the prompt passed to _run_claude_cli
        captured_prompts = []
        async def mock_cli(prompt, *a, **kw):
            captured_prompts.append(prompt)
            return ("validation output", 0)

        v._run_claude_cli = mock_cli
        v._score_acceptance = MagicMock(return_value={
            "status": "passed", "score": 0.9,
        })
        v._upload_report = MagicMock(return_value=None)

        asyncio.get_event_loop().run_until_complete(
            v.run({"model": "test"})
        )

        # The validation prompt should reference the service URL
        assert len(captured_prompts) == 1, \
            f"Expected 1 CLI call, got {len(captured_prompts)}"
        self.assertIn("http://localhost:8080", captured_prompts[0])
        self.assertIn("Running Service", captured_prompts[0])


# ---------------------------------------------------------------------------
# Orchestrator acceptance + service_url integration
# ---------------------------------------------------------------------------

class TestAcceptanceServiceURLIntegration(unittest.TestCase):

    @patch("orchestration._acceptance.AcceptanceValidator")
    def test_service_url_passed_to_validator(self, MockValidator):
        """_run_acceptance should pass service_url to validator."""
        orch = _make_orchestrator()

        mock_v = MagicMock()
        mock_v.run = AsyncMock(return_value={
            "status": "passed", "score": 0.92,
        })
        MockValidator.return_value = mock_v

        asyncio.get_event_loop().run_until_complete(
            orch._run_acceptance(
                {"model": "test"},
                service_url="http://localhost:3000",
            )
        )

        # Check that AcceptanceValidator was constructed with service_url
        call_kwargs = MockValidator.call_args[1]
        self.assertEqual(call_kwargs["service_url"], "http://localhost:3000")

    @patch("orchestration._acceptance.AcceptanceValidator")
    def test_no_env_fix_loop_with_service_url(self, MockValidator):
        """When service_url is set and env_failed, don't retry."""
        orch = _make_orchestrator()
        agent = MagicMock()
        agent.agent_id = "a1"
        agent.url = "http://127.0.0.1:8001"
        orch._agent_instances = {"a1": agent}

        mock_v = MagicMock()
        mock_v.run = AsyncMock(return_value={
            "status": "env_failed", "score": 0,
            "prep_error": "something",
        })
        MockValidator.return_value = mock_v

        result = asyncio.get_event_loop().run_until_complete(
            orch._run_acceptance(
                {"model": "test"},
                service_url="http://localhost:3000",
            )
        )

        # Should return failed immediately, no retry
        self.assertEqual(result["status"], "failed")
        self.assertEqual(MockValidator.call_count, 1)


if __name__ == "__main__":
    unittest.main()
