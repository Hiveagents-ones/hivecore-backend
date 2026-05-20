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


def test_run_agent_applies_skills_creator_llm_override(tmp_path, monkeypatch):
    """When SKILLS_CREATOR_LLM_* env are set, claude subprocess must see
    them as ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL (which is what Claude
    CLI actually reads) — and --model must be appended to the cmdline."""
    from orchestration.preview_builder.agent_runner import run_agent

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'worker-glm-key')
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://open.bigmodel.cn/api/anthropic')
    monkeypatch.setenv('SKILLS_CREATOR_LLM_API_KEY', 'dashscope-key-XYZ')
    monkeypatch.setenv(
        'SKILLS_CREATOR_LLM_BASE_URL',
        'https://dashscope.aliyuncs.com/apps/anthropic',
    )
    monkeypatch.setenv('SKILLS_CREATOR_LLM_MODEL', 'qwen3.5-plus')

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['env'] = kwargs.get('env')
        m = MagicMock()
        m.stdout = iter([b'[stage] done\n'])
        m.wait.return_value = 0
        m.returncode = 0
        return m

    with patch(
        'orchestration.preview_builder.agent_runner.subprocess.Popen',
        side_effect=fake_popen,
    ):
        run_agent(
            workdir=str(tmp_path),
            prompt='test',
            on_stage=lambda s, p=None: None,
            timeout=10,
        )

    # Subprocess env must carry override-resolved Anthropic credentials,
    # not the worker's default GLM credentials.
    env = captured['env']
    assert env['ANTHROPIC_API_KEY'] == 'dashscope-key-XYZ'
    assert env['ANTHROPIC_BASE_URL'] == (
        'https://dashscope.aliyuncs.com/apps/anthropic'
    )
    # cmdline must include --model qwen3.5-plus
    cmd = captured['cmd']
    assert '--model' in cmd
    assert cmd[cmd.index('--model') + 1] == 'qwen3.5-plus'


def test_run_agent_no_override_falls_back_to_worker_env(tmp_path, monkeypatch):
    """When SKILLS_CREATOR_LLM_* is NOT set, claude subprocess inherits
    the worker's default ANTHROPIC_* env (don't accidentally clobber it)."""
    from orchestration.preview_builder.agent_runner import run_agent

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'worker-default-key')
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://default.example.com')
    monkeypatch.delenv('SKILLS_CREATOR_LLM_API_KEY', raising=False)
    monkeypatch.delenv('SKILLS_CREATOR_LLM_BASE_URL', raising=False)
    monkeypatch.delenv('SKILLS_CREATOR_LLM_MODEL', raising=False)

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['env'] = kwargs.get('env')
        m = MagicMock()
        m.stdout = iter([b'[stage] done\n'])
        m.wait.return_value = 0
        m.returncode = 0
        return m

    with patch(
        'orchestration.preview_builder.agent_runner.subprocess.Popen',
        side_effect=fake_popen,
    ):
        run_agent(
            workdir=str(tmp_path),
            prompt='test',
            on_stage=lambda s, p=None: None,
            timeout=10,
        )

    env = captured['env']
    assert env['ANTHROPIC_API_KEY'] == 'worker-default-key'
    assert env['ANTHROPIC_BASE_URL'] == 'https://default.example.com'
    assert '--model' not in captured['cmd']
