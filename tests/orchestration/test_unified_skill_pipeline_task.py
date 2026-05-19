"""Celery task wrapper for unified_skill_pipeline (Phase C Task 13)."""
import pytest
from unittest.mock import patch


@pytest.mark.django_db
def test_unified_skill_pipeline_task_calls_run_pipeline():
    from orchestration.tasks import unified_skill_pipeline

    with patch(
        'orchestration.tasks.run_preview_pipeline',
    ) as mock_run:
        mock_run.return_value = {'status': 'done', 'preview_html_url': 'u'}

        # call synchronously (not via .delay)
        result = unified_skill_pipeline.apply(kwargs={
            'mode': 'evaluate',
            'skill_release_id': 'abc-123',
            'tenant_id': 'tenant-1',
        }).get()

    assert result['status'] == 'done'
    mock_run.assert_called_once_with(
        mode='evaluate',
        skill_release_id='abc-123',
        session_id=None,
        tenant_id='tenant-1',
        reason='',
        centrifugo_channel=None,
        reuse_feedback=False,
    )


def test_unified_skill_pipeline_routes_to_preview_build_queue():
    """The task must be routed to preview-build queue, not default."""
    from orchestration.tasks import unified_skill_pipeline
    # task.queue or task.routing_key check
    routing = getattr(unified_skill_pipeline, 'routing', {})
    queue = getattr(unified_skill_pipeline, 'queue', None) \
        or routing.get('queue')
    assert queue == 'preview-build'
