"""team_estimator emits per-role persona_candidates (Phase D Task 5)."""
import pytest
from unittest.mock import MagicMock, patch


@pytest.mark.django_db
def test_estimate_team_includes_persona_candidates_for_each_role():
    """LLM-emitted roles must include 3 persona candidates each."""
    from execution.models import PersonaProfile
    from api.team_estimator import estimate_team

    assert PersonaProfile.objects.filter(persona_id='evidence-driven').exists()

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.name = 'estimate_team_roles'
    fake_block.input = {
        'roles': [
            {
                'name': '前端工程师',
                'brief': '负责 React UI',
                'assigned_requirement_ids': ['1', '2'],
                'persona_candidates': [
                    {'persona_id': 'user-empathetic', 'brief': '用户视角',
                     'why_relevant': '需求强调交互体验'},
                    {'persona_id': 'iterative', 'brief': '迭代型',
                     'why_relevant': 'UI 不一次到位'},
                    {'persona_id': 'pattern-first', 'brief': '先抽象',
                     'why_relevant': '复用 UI 模式'},
                ],
            },
            {
                'name': '后端工程师',
                'brief': '负责 API + DB',
                'assigned_requirement_ids': ['3'],
                'persona_candidates': [
                    {'persona_id': 'defensive-engineer', 'brief': '防御型',
                     'why_relevant': '边界条件'},
                    {'persona_id': 'evidence-driven', 'brief': '证据驱动',
                     'why_relevant': '决策追溯'},
                    {'persona_id': 'principled-strict', 'brief': '严守原则',
                     'why_relevant': '规范代码'},
                ],
            },
        ],
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_resp.usage = MagicMock(input_tokens=100, output_tokens=200)
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'api.team_estimator._build_client',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        result = estimate_team([
            {'id': '1', 'content': '文章列表页'},
            {'id': '2', 'content': '文章详情页'},
            {'id': '3', 'content': 'localStorage 持久化'},
        ])

    roles = result['roles']
    assert len(roles) == 2
    for role in roles:
        assert 'persona_candidates' in role
        assert len(role['persona_candidates']) == 3
        for cand in role['persona_candidates']:
            assert cand['persona_id'].strip()
            assert PersonaProfile.objects.filter(
                persona_id=cand['persona_id'],
            ).exists()


@pytest.mark.django_db
def test_estimate_team_filters_invalid_persona_ids():
    """LLM-hallucinated persona_ids must be filtered.

    Strategy: keep valid candidates, pad with 'pragmatic-shipper' so each
    role still has 3 entries.
    """
    from api.team_estimator import estimate_team

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.name = 'estimate_team_roles'
    fake_block.input = {
        'roles': [
            {
                'name': '通用工程师',
                'brief': '...',
                'assigned_requirement_ids': ['1'],
                'persona_candidates': [
                    {'persona_id': 'evidence-driven', 'brief': 'A',
                     'why_relevant': 'a'},
                    {'persona_id': 'made-up-not-in-db', 'brief': 'B',
                     'why_relevant': 'b'},
                    {'persona_id': 'another-hallucinated', 'brief': 'C',
                     'why_relevant': 'c'},
                ],
            },
        ],
    }
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_resp.usage = MagicMock(input_tokens=100, output_tokens=200)
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'api.team_estimator._build_client',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        result = estimate_team([{'id': '1', 'content': 'x'}])

    role = result['roles'][0]
    ids = [c['persona_id'] for c in role['persona_candidates']]
    assert 'made-up-not-in-db' not in ids
    assert 'another-hallucinated' not in ids
    assert 'evidence-driven' in ids
    assert len(role['persona_candidates']) == 3
    assert 'pragmatic-shipper' in ids


@pytest.mark.django_db
def test_estimate_team_lists_personas_in_llm_prompt():
    """The LLM user prompt must include the persona catalog."""
    from api.team_estimator import estimate_team

    fake_block = MagicMock()
    fake_block.type = 'tool_use'
    fake_block.name = 'estimate_team_roles'
    fake_block.input = {'roles': []}
    fake_resp = MagicMock()
    fake_resp.content = [fake_block]
    fake_resp.usage = MagicMock(input_tokens=100, output_tokens=200)
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch(
        'api.team_estimator._build_client',
        return_value=(fake_client, 'qwen3.5-plus'),
    ):
        estimate_team([{'id': '1', 'content': 'x'}])

    call_kwargs = fake_client.messages.create.call_args.kwargs
    user_msg = next(
        m for m in call_kwargs['messages'] if m['role'] == 'user'
    )['content']
    assert 'evidence-driven' in user_msg
    assert 'pragmatic-shipper' in user_msg
