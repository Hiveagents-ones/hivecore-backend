"""R4 phase posts to /skills/{name}/eval-and-preview/ instead of
running inline pipeline (Phase E Task 18)."""
import pytest
from unittest.mock import patch, MagicMock


@pytest.mark.asyncio
async def test_r4_calls_eval_and_preview_endpoint_for_each_created_skill():
    """When trigger_skill_creation returns 'created' skills, the
    orchestrator must HTTP POST to eval-and-preview/ for each."""
    from orchestration.container_orchestrator import (
        _fire_eval_and_preview_for_created_skills,
    )

    api_client = MagicMock()
    api_client.post.return_value = {'task_id': 't1', 'status': 'queued'}

    create_result = {
        'created': [
            {'name': 'foo', 'version': 'v1',
             'requested_by_agents': ['Agent-1']},
            {'name': 'bar', 'version': 'v1',
             'requested_by_agents': ['Agent-1']},
        ],
        'failed': [],
    }

    await _fire_eval_and_preview_for_created_skills(
        api_client=api_client,
        create_result=create_result,
        round_id='round-x',
        reason='R4 auto',
    )

    # 2 POST calls, one per created skill
    assert api_client.post.call_count == 2
    paths = [c.args[0] for c in api_client.post.call_args_list]
    assert '/api/v1/skills/foo/eval-and-preview/' in paths
    assert '/api/v1/skills/bar/eval-and-preview/' in paths


@pytest.mark.asyncio
async def test_r4_skips_post_for_failed_creates():
    from orchestration.container_orchestrator import (
        _fire_eval_and_preview_for_created_skills,
    )
    api_client = MagicMock()
    api_client.post.return_value = {'task_id': 't', 'status': 'queued'}
    await _fire_eval_and_preview_for_created_skills(
        api_client=api_client,
        create_result={'created': [], 'failed': [{'name': 'x'}]},
        round_id='r',
        reason='',
    )
    api_client.post.assert_not_called()
