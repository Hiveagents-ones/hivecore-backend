"""unified_skill_pipeline end-to-end tests (Phase C Task 12)."""
import json
import os
import pytest
from unittest.mock import patch, MagicMock


@pytest.mark.django_db
def test_pipeline_create_mode_flips_session_status_to_test_done(tmp_path):
    """Wave-1 hotfix: SkillCreatorSession path must transition status
    `testing` → `test_done` after pipeline completes (was missed in
    pipeline.py:_persist_final). Otherwise publish stays 409 forever.
    """
    from django.contrib.auth import get_user_model
    from execution.models import SkillCreatorSession
    from orchestration.preview_builder.pipeline import run_pipeline

    User = get_user_model()
    user = User.objects.create_user(username='persist-status-test', password='x')
    sess = SkillCreatorSession.objects.create(
        user=user,
        status=SkillCreatorSession.Status.TESTING,
        draft_metadata={'name': 'hotfix-target'},
        draft_skill_md_body='# hotfix-target\n\nbody.',
    )

    def fake_run_agent(*, workdir, **kw):
        with open(os.path.join(workdir, 'benchmark.json'), 'w') as f:
            json.dump({'pass_rate': 0.9}, f)
        with open(os.path.join(workdir, 'review.html'), 'w') as f:
            f.write('<html>x</html>')
        return 0

    with patch(
        'orchestration.preview_builder.pipeline.run_agent',
        side_effect=fake_run_agent,
    ), patch(
        'orchestration.preview_builder.pipeline.upload_file',
        return_value={'oss_key': 'k', 'url': 'u', 'url_expires_at': None},
    ):
        run_pipeline(
            mode='create',
            session_id=str(sess.id),
            tenant_id='t',
            reason='',
            centrifugo_channel=None,
        )

    sess.refresh_from_db()
    assert sess.status == SkillCreatorSession.Status.TEST_DONE
    assert sess.preview_html_url == 'u'
    assert sess.benchmark == {'pass_rate': 0.9}


@pytest.mark.django_db
def test_pipeline_evaluate_mode_writes_skillrelease(tmp_path):
    """E2E with mocked agent: pipeline must persist preview_html_url +
    benchmark to the SkillRelease row."""
    from execution.models import SkillRelease
    from orchestration.preview_builder.pipeline import run_pipeline

    rel = SkillRelease.objects.create(
        name='unit-test-eval-skill',
        version='2026-05-19-test',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
        description='# SKILL.md body for test',
    )

    # Mock the agent so it doesn't really run; have it create the
    # expected output files in workdir.
    def fake_run_agent(*, workdir, prompt, on_stage, timeout, **kw):
        on_stage('drafting_evals', {})
        # Write the artifacts the pipeline expects
        with open(os.path.join(workdir, 'benchmark.json'), 'w') as f:
            json.dump({'pass_rate': 0.85, 'total_evals': 3}, f)
        with open(os.path.join(workdir, 'review.html'), 'w') as f:
            f.write('<html>review</html>')
        on_stage('done', {})
        return 0

    with patch(
        'orchestration.preview_builder.pipeline.run_agent',
        side_effect=fake_run_agent,
    ), patch(
        'orchestration.preview_builder.pipeline.upload_file',
    ) as mock_up:
        # Make uploads return predictable URLs
        def stub_upload(*, local_path, artifact_kind, **kw):
            return {
                'oss_key': f'tenant-x/skill/y-{artifact_kind}.bin',
                'url': f'https://signed/{artifact_kind}',
                'url_expires_at': None,
            }
        mock_up.side_effect = stub_upload

        result = run_pipeline(
            mode='evaluate',
            skill_release_id=str(rel.id),
            tenant_id='tenant-x',
            reason='unit test',
            centrifugo_channel=None,
        )

    rel.refresh_from_db()
    assert rel.preview_html_url == 'https://signed/review'
    assert rel.preview_oss_key.endswith('-review.bin')
    assert rel.benchmark == {'pass_rate': 0.85, 'total_evals': 3}
    assert result['status'] == 'done'


@pytest.mark.django_db
def test_pipeline_evaluate_mode_promotes_to_beta_when_pass_rate_high(tmp_path):
    from execution.models import SkillRelease
    from orchestration.preview_builder.pipeline import run_pipeline

    rel = SkillRelease.objects.create(
        name='promote-test', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
        description='# x',
        tier=SkillRelease.Tier.EXPERIMENTAL,
        is_current=True,
    )

    def fake_run_agent(*, workdir, **kw):
        with open(os.path.join(workdir, 'benchmark.json'), 'w') as f:
            json.dump({'pass_rate': 0.85}, f)
        with open(os.path.join(workdir, 'review.html'), 'w') as f:
            f.write('<html>x</html>')
        return 0

    with patch(
        'orchestration.preview_builder.pipeline.run_agent',
        side_effect=fake_run_agent,
    ), patch(
        'orchestration.preview_builder.pipeline.upload_file',
        return_value={'oss_key': 'k', 'url': 'u', 'url_expires_at': None},
    ):
        run_pipeline(
            mode='evaluate',
            skill_release_id=str(rel.id),
            tenant_id='t',
            reason='',
            centrifugo_channel=None,
        )

    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.BETA  # promoted


@pytest.mark.django_db
def test_pipeline_evaluate_mode_low_pass_rate_no_promote(tmp_path):
    from execution.models import SkillRelease
    from orchestration.preview_builder.pipeline import run_pipeline

    rel = SkillRelease.objects.create(
        name='no-promote-test', version='v1',
        hivecore_type='knowledge', hivecore_tier='workshop',
        description='# x',
        tier=SkillRelease.Tier.EXPERIMENTAL,
        is_current=True,
    )

    def fake_run_agent(*, workdir, **kw):
        with open(os.path.join(workdir, 'benchmark.json'), 'w') as f:
            json.dump({'pass_rate': 0.4}, f)
        with open(os.path.join(workdir, 'review.html'), 'w') as f:
            f.write('<html>x</html>')
        return 0

    with patch(
        'orchestration.preview_builder.pipeline.run_agent',
        side_effect=fake_run_agent,
    ), patch(
        'orchestration.preview_builder.pipeline.upload_file',
        return_value={'oss_key': 'k', 'url': 'u', 'url_expires_at': None},
    ):
        run_pipeline(
            mode='evaluate',
            skill_release_id=str(rel.id),
            tenant_id='t',
            reason='',
            centrifugo_channel=None,
        )

    rel.refresh_from_db()
    assert rel.tier == SkillRelease.Tier.EXPERIMENTAL  # NOT promoted
