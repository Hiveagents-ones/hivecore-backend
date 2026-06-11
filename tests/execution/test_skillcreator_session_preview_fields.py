"""SkillCreatorSession 新增 preview_html_url / benchmark / eval_log /
workspace_oss_prefix 字段单测 (Phase A Task 2)."""
import pytest


@pytest.mark.django_db
def test_session_has_new_fields_defaults():
    from execution.models import SkillCreatorSession
    from tenants.models import Tenant
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='test-task2', password='x')
    tenant = Tenant.objects.create(name='t-task2')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
    )
    assert sess.preview_html_url == ''
    assert sess.benchmark == {}
    assert sess.eval_log == []
    assert sess.workspace_oss_prefix == ''


@pytest.mark.django_db
def test_session_eval_log_appends():
    from execution.models import SkillCreatorSession
    from tenants.models import Tenant
    from django.contrib.auth import get_user_model
    User = get_user_model()
    user = User.objects.create(username='test-task2b', password='x')
    tenant = Tenant.objects.create(name='t-task2b')
    sess = SkillCreatorSession.objects.create(
        user=user, tenant=tenant,
        eval_log=[{'stage': 'drafting_evals', 'ts': '2026-05-19T10:00:00Z'}],
    )
    sess.eval_log.append({'stage': 'done', 'ts': '2026-05-19T10:05:00Z'})
    sess.save(update_fields=['eval_log'])
    sess.refresh_from_db()
    assert len(sess.eval_log) == 2
    assert sess.eval_log[1]['stage'] == 'done'
