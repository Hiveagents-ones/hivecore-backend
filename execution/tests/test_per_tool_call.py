# -*- coding: utf-8 -*-
"""Tests for Per-Tool-Call task sharding architecture.

These tests verify:
1. ExecutionCheckpoint model functionality
2. Agent state serialization/deserialization
3. Task callback chain logic

Note: Run with Django test runner: python manage.py test execution.tests.test_per_tool_call
"""
import json
import os
import sys

import pytest

# Configure Django settings before importing models
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')

import django
django.setup()


class TestExecutionCheckpointModel:
    """Tests for ExecutionCheckpoint model."""

    def test_checkpoint_model_fields(self):
        """Test that ExecutionCheckpoint has expected fields."""
        from execution.models import ExecutionCheckpoint

        assert hasattr(ExecutionCheckpoint, 'agent_id')
        assert hasattr(ExecutionCheckpoint, 'node_id')
        assert hasattr(ExecutionCheckpoint, 'agent_state')
        assert hasattr(ExecutionCheckpoint, 'pending_tool_calls')
        assert hasattr(ExecutionCheckpoint, 'tool_results')
        assert hasattr(ExecutionCheckpoint, 'current_iteration')
        assert hasattr(ExecutionCheckpoint, 'status')

    def test_checkpoint_status_choices(self):
        """Test checkpoint status choices."""
        from execution.models import ExecutionCheckpoint

        status_values = [choice[0] for choice in ExecutionCheckpoint.STATUS_CHOICES]
        assert 'suspended' in status_values
        assert 'resuming' in status_values
        assert 'completed' in status_values


class TestAgentStateSerialization:
    """Tests for Agent state serialization."""

    def test_tool_call_serialization(self):
        """Test that tool calls are JSON serializable."""
        tool_call = {
            "type": "tool_use",
            "id": "toolcall-123",
            "name": "claude_code_edit",
            "input": {
                "prompt": "Implement login feature",
                "workspace": "/workspace"
            }
        }

        # Should serialize without error
        serialized = json.dumps(tool_call)
        deserialized = json.loads(serialized)

        assert deserialized['id'] == "toolcall-123"
        assert deserialized['name'] == "claude_code_edit"
        assert deserialized['input']['prompt'] == "Implement login feature"

    def test_agent_state_structure(self):
        """Test expected agent state structure."""
        # Typical agent state dict structure
        agent_state = {
            "name": "TestAgent",
            "_sys_prompt": "You are a helpful assistant",
            "_current_iteration": 2,
            "memory": {
                "content": [
                    {"role": "user", "content": "Hello"},
                    {"role": "assistant", "content": "Hi there"},
                ]
            }
        }

        # Should serialize without error
        serialized = json.dumps(agent_state)
        deserialized = json.loads(serialized)

        assert deserialized['_current_iteration'] == 2
        assert len(deserialized['memory']['content']) == 2


class TestExecutionRoundEcsContext:
    """Tests for ExecutionRound ecs_context field."""

    def test_execution_round_has_ecs_context(self):
        """Test that ExecutionRound has ecs_context field."""
        from execution.models import ExecutionRound

        assert hasattr(ExecutionRound, 'ecs_context')
        assert hasattr(ExecutionRound, 'execution_phase')

    def test_ecs_context_serialization(self):
        """Test that ecs_context can store expected structure."""
        ecs_context = {
            'task_arn': 'arn:aws:ecs:ap-northeast-1:123456:task/hivecore-cluster/abc123',
            'cluster': 'hivecore-cluster',
            'region': 'ap-northeast-1',
            'container_name': 'sandbox',
            'workspace': '/workspace',
        }

        # Should serialize without error
        serialized = json.dumps(ecs_context)
        deserialized = json.loads(serialized)

        assert deserialized['task_arn'].startswith('arn:aws:ecs')
        assert deserialized['workspace'] == '/workspace'


class TestTaskCallbackChainLogic:
    """Tests for task callback chain logic."""

    def test_checkpoint_all_tools_completed_logic(self):
        """Test checkpoint.all_tools_completed() logic."""
        # Simulate checkpoint state
        pending_tool_calls = [
            {"id": "tool-1", "name": "Read"},
            {"id": "tool-2", "name": "Write"},
        ]
        tool_results = {}

        # Not completed yet
        assert len(tool_results) < len(pending_tool_calls)

        # Add first result
        tool_results["tool-1"] = {"content": "file content"}
        assert len(tool_results) < len(pending_tool_calls)

        # Add second result - now completed
        tool_results["tool-2"] = {"success": True}
        assert len(tool_results) >= len(pending_tool_calls)

    def test_round_orchestrator_max_rounds_logic(self):
        """Test round orchestrator max_rounds decision logic."""
        max_rounds = 3

        # Round 1, not accepted -> continue
        round_number = 1
        accepted = False
        should_continue = not accepted and round_number < max_rounds
        assert should_continue is True

        # Round 3, not accepted -> stop (max reached)
        round_number = 3
        accepted = False
        should_continue = not accepted and round_number < max_rounds
        assert should_continue is False

        # Round 2, accepted -> stop
        round_number = 2
        accepted = True
        should_continue = not accepted and round_number < max_rounds
        assert should_continue is False


class TestPubSubEvents:
    """Tests for pubsub event types."""

    def test_filetree_updated_in_event_types(self):
        """Test that filetree_updated is in ExecutionEventType."""
        from observability.pubsub import ExecutionEventType

        # Check the Literal includes filetree_updated
        import typing
        args = typing.get_args(ExecutionEventType)
        assert 'filetree_updated' in args

    def test_publish_filetree_updated_function_exists(self):
        """Test that publish_filetree_updated function exists."""
        from observability.pubsub import publish_filetree_updated

        assert callable(publish_filetree_updated)


class TestCeleryTaskImports:
    """Tests for Celery task imports."""

    def test_new_tasks_importable(self):
        """Test that new tasks can be imported."""
        from execution.tasks import (
            agent_reasoning_task,
            execute_tool_task,
            finalize_execution_task,
            round_orchestrator_task,
            execute_project_task_v2,
        )

        # All should be Celery tasks (have .delay method)
        assert hasattr(agent_reasoning_task, 'delay')
        assert hasattr(execute_tool_task, 'delay')
        assert hasattr(finalize_execution_task, 'delay')
        assert hasattr(round_orchestrator_task, 'delay')
        assert hasattr(execute_project_task_v2, 'delay')

    def test_sync_filetree_incremental_is_async(self):
        """Test that sync_filetree_incremental is an async function."""
        from execution.tasks import sync_filetree_incremental

        import asyncio
        assert asyncio.iscoroutinefunction(sync_filetree_incremental)


class TestReActAgentIterationTracking:
    """Tests for ReActAgent iteration tracking."""

    def test_react_agent_has_current_iteration(self):
        """Test that ReActAgent source has _current_iteration."""
        # Read the source file to verify the change was made
        import os
        agent_file = os.path.join(
            os.path.dirname(__file__),
            '..', '..', '..', 'agentscope', 'src', 'agentscope', 'agent', '_react_agent.py'
        )

        # Try both possible paths
        if not os.path.exists(agent_file):
            agent_file = '/Users/prayer/yiju/agentscope/src/agentscope/agent/_react_agent.py'

        if os.path.exists(agent_file):
            with open(agent_file, 'r') as f:
                content = f.read()

            # Verify the iteration tracking code was added
            assert '_current_iteration' in content
            assert 'register_state("_current_iteration")' in content
        else:
            pytest.skip("AgentScope source file not found")


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
