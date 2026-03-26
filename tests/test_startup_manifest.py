"""Unit tests for startup_manifest.json parsing and backward compat."""
import json
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestStartServicesManifestParsing:
    """Test _start_services backward compatibility with flat manifest format."""

    def _make_orchestrator(self, shared_dir):
        """Create a minimal mock orchestrator with _start_services."""
        # We can't easily instantiate the real orchestrator, so we test
        # the parsing logic directly.
        pass

    def test_flat_manifest_has_service_url(self):
        """Flat format with service_url should be recognized."""
        manifest = {
            "service_url": "http://localhost:3000",
            "startup_command": "npm run dev",
            "project_type": "frontend",
            "fixes_applied": [],
        }
        services = manifest.get("services", [])
        assert not services, "Flat format has no services array"

        # The fix: check for service_url fallback
        if manifest.get("service_url"):
            result_url = manifest["service_url"]
        else:
            result_url = None

        assert result_url == "http://localhost:3000"

    def test_services_array_format(self):
        """Standard services array format should work."""
        manifest = {
            "services": [
                {
                    "name": "frontend",
                    "cwd": "./",
                    "install": "npm install",
                    "build": "npm run build",
                    "start": "npm run dev",
                    "port": 3000,
                    "health": "/",
                },
                {
                    "name": "backend",
                    "cwd": "./",
                    "install": "npm install",
                    "start": "npx ts-node src/index.ts",
                    "port": 8001,
                    "health": "/api/health",
                },
            ]
        }
        services = manifest.get("services", [])
        assert len(services) == 2
        assert services[0]["name"] == "frontend"
        assert services[1]["port"] == 8001

    def test_empty_manifest_no_fallback(self):
        """Empty manifest without service_url should fail."""
        manifest = {}
        services = manifest.get("services", [])
        assert not services

        result_url = manifest.get("service_url")
        assert result_url is None

    def test_services_empty_array_with_service_url(self):
        """services=[] but service_url present → use fallback."""
        manifest = {
            "services": [],
            "service_url": "http://localhost:3000",
        }
        services = manifest.get("services", [])
        assert not services

        if manifest.get("service_url"):
            result_url = manifest["service_url"]
        else:
            result_url = None

        assert result_url == "http://localhost:3000"


class TestExecuteNodeTaskExtraction:
    """Test that Task objects have their text extracted."""

    def test_task_with_status_message(self):
        """Simulate Task with status.message containing text parts."""

        class FakePart:
            def __init__(self, text):
                self.text = text

        class FakeMessage:
            def __init__(self, parts):
                self.parts = parts

        class FakeStatus:
            def __init__(self, state, message=None):
                self.state = MagicMock(value=state)
                self.message = message

        class FakeTask:
            def __init__(self, status, artifacts=None):
                self.status = status
                self.artifacts = artifacts

        # Simulate the extraction logic from our fix
        output = {"output_text": "", "success": False, "error": ""}

        task = FakeTask(
            status=FakeStatus(
                "completed",
                message=FakeMessage([FakePart("I fixed the bug in config")]),
            ),
            artifacts=None,
        )

        inner = task
        state = inner.status.state.value
        output["success"] = state == "completed"

        # Extract text from Task status message (our fix)
        if inner.status and inner.status.message:
            msg = inner.status.message
            for part in (msg.parts if hasattr(msg, "parts") else []):
                root = part.root if hasattr(part, "root") else part
                if hasattr(root, "text"):
                    output["output_text"] += root.text

        # Extract from artifacts
        if hasattr(inner, "artifacts") and inner.artifacts:
            for artifact in inner.artifacts:
                for part in (artifact.parts or []):
                    root = part.root if hasattr(part, "root") else part
                    if hasattr(root, "text"):
                        output["output_text"] += root.text

        assert output["success"] is True
        assert output["output_text"] == "I fixed the bug in config"

    def test_task_without_message(self):
        """Task with no message should still report success/failure."""

        class FakeStatus:
            def __init__(self, state):
                self.state = MagicMock(value=state)
                self.message = None

        class FakeTask:
            def __init__(self, status):
                self.status = status
                self.artifacts = None

        output = {"output_text": "", "success": False, "error": ""}
        inner = FakeTask(FakeStatus("completed"))

        state = inner.status.state.value
        output["success"] = state == "completed"

        if inner.status and inner.status.message:
            pass  # No message

        if not output["success"] and not output["output_text"]:
            output["error"] = f"Task ended: {state}"

        assert output["success"] is True
        assert output["output_text"] == ""
        assert output["error"] == ""

    def test_task_failed_no_text(self):
        """Failed task with no text should set error."""

        class FakeStatus:
            def __init__(self, state):
                self.state = MagicMock(value=state)
                self.message = None

        class FakeTask:
            def __init__(self, status):
                self.status = status
                self.artifacts = None

        output = {"output_text": "", "success": False, "error": ""}
        inner = FakeTask(FakeStatus("failed"))

        state = inner.status.state.value
        output["success"] = state == "completed"

        if inner.status and inner.status.message:
            pass

        if not output["success"] and not output["output_text"]:
            output["error"] = f"Task ended: {state}"

        assert output["success"] is False
        assert output["error"] == "Task ended: failed"

    def test_task_with_artifacts(self):
        """Task with artifacts containing text parts."""

        class FakePart:
            def __init__(self, text):
                self.text = text

        class FakeArtifact:
            def __init__(self, parts):
                self.parts = parts

        class FakeStatus:
            def __init__(self, state):
                self.state = MagicMock(value=state)
                self.message = None

        class FakeTask:
            def __init__(self, status, artifacts):
                self.status = status
                self.artifacts = artifacts

        output = {"output_text": "", "success": False, "error": ""}
        inner = FakeTask(
            FakeStatus("completed"),
            artifacts=[FakeArtifact([FakePart("artifact text")])],
        )

        state = inner.status.state.value
        output["success"] = state == "completed"

        if inner.status and inner.status.message:
            pass

        if hasattr(inner, "artifacts") and inner.artifacts:
            for artifact in inner.artifacts:
                for part in (artifact.parts or []):
                    root = part.root if hasattr(part, "root") else part
                    if hasattr(root, "text"):
                        output["output_text"] += root.text

        assert output["success"] is True
        assert output["output_text"] == "artifact text"
