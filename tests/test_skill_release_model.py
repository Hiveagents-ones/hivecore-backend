"""Unit tests for execution.models.SkillRelease (P-G.2 Task 1)."""
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase

from execution.models import SkillRelease
from tenants.models import Tenant

User = get_user_model()


class SkillReleaseModelTest(TestCase):
    """SkillRelease — versioned skill bundle in the OSS registry."""

    def _make(self, **overrides):
        defaults = dict(
            name='fastapi-async',
            version='2026-05-12-001',
            oss_key='skills/fastapi-async/2026-05-12-001.tar.gz',
            tier=SkillRelease.Tier.BETA,
            is_current=False,
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            for_templates=['code-backend'],
        )
        defaults.update(overrides)
        return SkillRelease.objects.create(**defaults)

    # ---- basic create ----

    def test_create_minimal(self):
        sr = self._make()
        self.assertEqual(sr.name, 'fastapi-async')
        self.assertEqual(sr.version, '2026-05-12-001')
        self.assertEqual(sr.tier, 'beta')
        self.assertFalse(sr.is_current)

    def test_name_version_unique_together(self):
        """Same (name, version) must not be insertable twice — collision."""
        self._make(version='v1')
        with self.assertRaises(IntegrityError):
            self._make(version='v1')

    def test_same_name_different_version_ok(self):
        self._make(version='v1')
        self._make(version='v2')
        self.assertEqual(SkillRelease.objects.filter(name='fastapi-async').count(), 2)

    # ---- is_current uniqueness per (name, tier) ----

    def test_one_current_per_name_tier(self):
        """At most one is_current=True per (name, tier).

        Two different (name, tier) combinations may each have one
        is_current — only collisions within the same combination fail.
        """
        self._make(version='v1', is_current=True)
        with self.assertRaises(IntegrityError):
            self._make(version='v2', is_current=True)

    def test_different_tiers_each_can_be_current(self):
        """Same name in beta vs production each gets its own is_current."""
        self._make(version='v1', tier='beta', is_current=True)
        self._make(version='v2', tier='production', is_current=True)
        self.assertEqual(
            SkillRelease.objects.filter(name='fastapi-async', is_current=True).count(),
            2,
        )

    def test_different_names_each_can_be_current(self):
        """Different skill names don't share the is_current constraint."""
        self._make(name='fastapi-async', version='v1', is_current=True)
        self._make(name='react-spa', version='v1', is_current=True)
        self.assertEqual(SkillRelease.objects.filter(is_current=True).count(), 2)

    # ---- enum coverage ----

    def test_hivecore_type_choices(self):
        """All 7+1 HiveCore types accepted (persona / persona_modifier / knowledge
        / workflow / tools / gates / memory / collaboration)."""
        types = [
            SkillRelease.HivecoreType.PERSONA,
            SkillRelease.HivecoreType.PERSONA_MODIFIER,
            SkillRelease.HivecoreType.KNOWLEDGE,
            SkillRelease.HivecoreType.WORKFLOW,
            SkillRelease.HivecoreType.TOOLS,
            SkillRelease.HivecoreType.GATES,
            SkillRelease.HivecoreType.MEMORY,
            SkillRelease.HivecoreType.COLLABORATION,
        ]
        for i, t in enumerate(types):
            self._make(version=f'v{i}', hivecore_type=t)
        self.assertEqual(SkillRelease.objects.count(), len(types))

    def test_hivecore_tier_choices(self):
        """All 5 BodyTier values accepted."""
        tiers = ['sandboxed', 'reader', 'communicator', 'workshop', 'admin']
        for i, t in enumerate(tiers):
            self._make(version=f'v{i}', hivecore_tier=t)
        self.assertEqual(SkillRelease.objects.count(), len(tiers))

    # ---- author tenant FK ----

    def test_platform_skill_has_no_author_tenant(self):
        sr = self._make()
        self.assertIsNone(sr.created_by_tenant)

    def test_tenant_authored_skill(self):
        t = Tenant.objects.create(name='author-tenant')
        sr = self._make(created_by_tenant=t)
        self.assertEqual(sr.created_by_tenant_id, t.id)
        # reverse relation
        self.assertEqual(t.authored_skills.count(), 1)

    # ---- for_templates JSON ----

    def test_for_templates_default_empty_list(self):
        sr = SkillRelease.objects.create(
            name='generic', version='v1',
            oss_key='skills/generic/v1.tar.gz',
            hivecore_type='workflow',
        )
        self.assertEqual(sr.for_templates, [])

    def test_for_templates_multi_value(self):
        sr = self._make(for_templates=['code-frontend', 'code-backend', 'design'])
        sr.refresh_from_db()
        self.assertEqual(set(sr.for_templates), {'code-frontend', 'code-backend', 'design'})


# -----------------------------------------------------------------------------
# P-G.4 Task 1: author/royalty/cost/desc_short field coverage
# -----------------------------------------------------------------------------


@pytest.mark.django_db
def test_skillrelease_persists_author_royalty_cost_desc_short():
    """P-G.4 Task 1: schema columns exist with documented defaults."""
    author = User.objects.create_user(
        username='royalty-author',
        email='royalty@example.com',
        password='pw',
    )
    rel = SkillRelease.objects.create(
        name='royalty-skill',
        version='2026-05-14-001',
        oss_key='skills/royalty-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.WORKFLOW,
        author_user=author,
        royalty_percent=Decimal('15.5'),
        est_cost_cny=Decimal('0.0200'),
        description_short='Short summary for init payload (<=500 chars).',
    )
    assert rel.author_user_id == author.id
    assert rel.royalty_percent == Decimal('15.5')
    assert rel.est_cost_cny == Decimal('0.0200')
    assert rel.description_short == 'Short summary for init payload (<=500 chars).'


@pytest.mark.django_db
def test_skillrelease_platform_defaults_for_new_fields():
    """P-G.4 Task 1: platform-provided skill has documented field defaults."""
    rel = SkillRelease.objects.create(
        name='platform-skill',
        version='2026-05-14-001',
        oss_key='skills/platform-skill/2026-05-14-001.tar.gz',
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
    )
    assert rel.author_user is None
    assert rel.royalty_percent == Decimal('0')
    assert rel.est_cost_cny is None
    assert rel.description_short == ''
