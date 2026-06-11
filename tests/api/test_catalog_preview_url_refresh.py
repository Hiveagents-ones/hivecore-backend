"""Catalog serializer must refresh expired preview_html_url URL."""
import datetime
import pytest
from unittest.mock import patch


@pytest.mark.django_db
def test_serializer_exposes_preview_html_url():
    from execution.models import SkillRelease
    from api.serializers_skills import SkillCatalogSerializer
    rel = SkillRelease.objects.create(
        name='catalog-test', version='v1',
        oss_key='ok/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        preview_html_url='https://signed.example/x',
        preview_oss_key='t/x/review-aaa.html',
        preview_signed_until=(
            datetime.datetime.utcnow() + datetime.timedelta(hours=10)
        ),
    )
    data = SkillCatalogSerializer(rel).data
    assert data['preview_html_url'] == 'https://signed.example/x'


@pytest.mark.django_db
def test_serializer_resigns_when_url_expired():
    from execution.models import SkillRelease
    from api.serializers_skills import SkillCatalogSerializer
    expired = datetime.datetime.utcnow() - datetime.timedelta(hours=1)
    rel = SkillRelease.objects.create(
        name='catalog-resign', version='v1',
        oss_key='ok/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
        preview_html_url='https://OLD-stale-url.example',
        preview_oss_key='t/x/review-bbb.html',
        preview_signed_until=expired,
    )

    fresh_url = 'https://NEW-fresh-url.example'
    fresh_expires = (
        datetime.datetime.utcnow() + datetime.timedelta(hours=24)
    )
    with patch(
        'api.serializers_skills.sign_existing_key',
    ) as mock_sign:
        mock_sign.return_value = {
            'oss_key': rel.preview_oss_key,
            'url': fresh_url,
            'url_expires_at': fresh_expires,
        }
        data = SkillCatalogSerializer(rel).data

    assert data['preview_html_url'] == fresh_url
    # DB updated
    rel.refresh_from_db()
    assert rel.preview_html_url == fresh_url
    now = datetime.datetime.now(datetime.timezone.utc)
    assert rel.preview_signed_until > now


@pytest.mark.django_db
def test_serializer_skips_resign_when_no_oss_key():
    """Old rows without preview_oss_key should not error."""
    from execution.models import SkillRelease
    from api.serializers_skills import SkillCatalogSerializer
    rel = SkillRelease.objects.create(
        name='old-row', version='v1',
        oss_key='ok/v1.tar.gz',
        hivecore_type='knowledge', hivecore_tier='workshop',
    )
    data = SkillCatalogSerializer(rel).data
    assert data['preview_html_url'] == ''
