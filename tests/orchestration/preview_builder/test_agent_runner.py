"""Claude Code agent runner tests (Phase C Task 11)."""
import json
import os
import pytest
from unittest.mock import patch, MagicMock


def test_build_prompt_create_mode():
    from orchestration.preview_builder.agent_runner import build_prompt
    p = build_prompt(
        mode='create',
        reason='User wants a skill that does X',
        reuse_feedback=False,
    )
    assert 'skill-creator' in p.lower()
    assert 'materials/' in p
    # skill-creator full flow
    assert 'eval-viewer' in p.lower() or 'generate_review' in p.lower()


def test_build_prompt_evaluate_mode():
    from orchestration.preview_builder.agent_runner import build_prompt
    p = build_prompt(
        mode='evaluate',
        reason='Auto-create from R4',
        reuse_feedback=False,
    )
    assert 'skill/SKILL.md' in p
    # Skip Capture Intent + Interview
    assert 'skip' in p.lower() or 'already' in p.lower()


def test_build_prompt_reuse_feedback():
    from orchestration.preview_builder.agent_runner import build_prompt
    p = build_prompt(
        mode='create',
        reason='',
        reuse_feedback=True,
    )
    assert 'feedback.json' in p


def test_run_agent_records_stdout_stage_events(tmp_path):
    """Run agent with a fake subprocess; capture stage events parsed
    from stdout lines like '[stage] running_with_skill'."""
    from orchestration.preview_builder.agent_runner import run_agent

    events = []

    def collect(stage, payload=None):
        events.append((stage, payload or {}))

    fake_stdout_lines = [
        b'[stage] drafting_evals\n',
        b'some normal log line\n',
        b'[stage] running_with_skill eval=0 attempt=1\n',
        b'[stage] done\n',
    ]

    fake_proc = MagicMock()
    fake_proc.stdout = iter(fake_stdout_lines)
    fake_proc.wait.return_value = 0
    fake_proc.returncode = 0

    with patch(
        'orchestration.preview_builder.agent_runner.subprocess.Popen',
        return_value=fake_proc,
    ):
        exit_code = run_agent(
            workdir=str(tmp_path),
            prompt='test prompt',
            on_stage=collect,
            timeout=10,
        )

    assert exit_code == 0
    stages = [s for s, _ in events]
    assert 'drafting_evals' in stages
    assert 'running_with_skill' in stages
    assert 'done' in stages


def test_run_agent_nonzero_exit_raises(tmp_path):
    from orchestration.preview_builder.agent_runner import (
        run_agent, AgentRunError,
    )

    fake_proc = MagicMock()
    fake_proc.stdout = iter([b'something bad\n'])
    fake_proc.wait.return_value = 1
    fake_proc.returncode = 1

    with patch(
        'orchestration.preview_builder.agent_runner.subprocess.Popen',
        return_value=fake_proc,
    ):
        with pytest.raises(AgentRunError, match='exit code 1'):
            run_agent(
                workdir=str(tmp_path),
                prompt='test',
                on_stage=lambda s, p=None: None,
                timeout=10,
            )
