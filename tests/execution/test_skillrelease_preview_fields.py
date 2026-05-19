"""SkillRelease 新增 preview_html_url / preview_oss_key /
preview_signed_until / benchmark 字段单测 (Phase A Task 1)."""
import pytest
from datetime import datetime, timezone, timedelta


@pytest.mark.django_db
def test_skillrelease_has_preview_html_url_default_empty():
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='test-preview-fields',
        version='2026-05-19-001',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
    )
    assert rel.preview_html_url == ''
    assert rel.preview_oss_key == ''
    assert rel.preview_signed_until is None
    assert rel.benchmark == {}


@pytest.mark.django_db
def test_skillrelease_preview_html_url_persists():
    from execution.models import SkillRelease
    rel = SkillRelease.objects.create(
        name='test-preview-persist',
        version='2026-05-19-002',
        hivecore_type='knowledge',
        hivecore_tier='workshop',
        preview_html_url='https://test-hives-preview-cache.oss-cn-hangzhou.aliyuncs.com/preview.html?Signature=xxx',
        preview_oss_key='tenant-1/skill-foo/review-abc.html',
        preview_signed_until=datetime(2026, 5, 20, tzinfo=timezone.utc),
        benchmark={'pass_rate': 0.85, 'total_evals': 3},
    )
    rel.refresh_from_db()
    assert rel.preview_html_url.startswith('https://')
    assert rel.preview_oss_key == 'tenant-1/skill-foo/review-abc.html'
    assert rel.preview_signed_until == datetime(2026, 5, 20, tzinfo=timezone.utc)
    assert rel.benchmark['pass_rate'] == 0.85
