"""Tests for SkillRelease.price_credits + tags (波 1 Task 1)."""
import pytest
from execution.models import SkillRelease


@pytest.mark.django_db
def test_skill_release_price_credits_default_zero():
    r = SkillRelease.objects.create(
        name='t-default-price', version='v1',
        oss_key='skills/t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )
    assert r.price_credits == 0


@pytest.mark.django_db
def test_skill_release_tags_default_empty_list():
    r = SkillRelease.objects.create(
        name='t-default-tags', version='v1',
        oss_key='skills/t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )
    assert r.tags == []


@pytest.mark.django_db
def test_skill_release_accepts_tags_array():
    r = SkillRelease.objects.create(
        name='t-with-tags', version='v1',
        oss_key='skills/t/v1.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        price_credits=150,
        tags=['数据清洗', 'Python', 'NodeJS'],
    )
    r.refresh_from_db()
    assert r.price_credits == 150
    assert r.tags == ['数据清洗', 'Python', 'NodeJS']
