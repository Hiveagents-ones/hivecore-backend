"""Unit tests for orchestration.bundle_resolver.resolve_bundle_url."""
import os
import uuid
from unittest.mock import patch

from django.test import TestCase

from api.models import Project
from execution.models import BundleRelease, ExecutionRound
from orchestration.bundle_resolver import resolve_bundle_url
from tenants.models import Tenant


class BundleResolverTest(TestCase):
    """Priority: per-round pin → production current → env → empty."""

    def setUp(self):
        # Migration 0018_bundle_release seeds 'v125.0' (production,
        # is_current=True) and 'v119.3' (beta, is_current=False). Tests
        # construct their own fixtures, so wipe the seed first to avoid
        # version / partial-unique collisions.
        BundleRelease.objects.all().delete()
        self.tenant = Tenant.objects.create(name='t-bundle-test')
        self.project = Project.objects.create(
            tenant=self.tenant, name='p', description='',
        )
        self.er = ExecutionRound.objects.create(
            tenant=self.tenant, project=self.project,
            round_number=1, requirement_text='x',
        )

    def _make_release(self, version, tier, is_current=False, url=None):
        return BundleRelease.objects.create(
            version=version,
            url=url or f'https://example.com/{version}.tar.gz',
            tier=tier, is_current=is_current,
        )

    def test_per_round_pin_wins_over_production(self):
        self._make_release(
            'v125.0', BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        beta = self._make_release('v119.3', BundleRelease.Tier.BETA)
        self.er.bundle_version = 'v119.3'
        self.er.save(update_fields=['bundle_version'])

        url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, beta.url)

    def test_falls_back_to_production_when_pin_missing(self):
        prod = self._make_release(
            'v125.0', BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        # bundle_version refers to a non-existent release
        self.er.bundle_version = 'v999-nope'
        self.er.save(update_fields=['bundle_version'])

        url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, prod.url)

    def test_production_when_no_pin(self):
        prod = self._make_release(
            'v125.0', BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, prod.url)

    def test_env_fallback_when_no_production(self):
        with patch.dict(os.environ, {'CODE_BUNDLE_URL': 'https://env.tar.gz'}):
            url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, 'https://env.tar.gz')

    def test_empty_when_nothing_configured(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CODE_BUNDLE_URL', None)
            url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, '')

    def test_missing_round_falls_back_to_production(self):
        prod = self._make_release(
            'v125.0', BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        bogus_id = str(uuid.uuid4())
        url = resolve_bundle_url(bogus_id)
        self.assertEqual(url, prod.url)

    def test_beta_tier_not_used_as_default(self):
        # Only a beta exists (is_current=False). Should fall back to env.
        self._make_release(
            'v119.3', BundleRelease.Tier.BETA, is_current=False,
        )
        with patch.dict(os.environ, {'CODE_BUNDLE_URL': 'https://env.tar.gz'}):
            os.environ.pop('BUNDLE_DEFAULT_TIER', None)
            url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, 'https://env.tar.gz')

    def test_env_default_tier_beta_picks_beta_current(self):
        # Staging deploy: BUNDLE_DEFAULT_TIER=beta lets the resolver
        # pick up beta-tier current bundle without a per-round pin.
        beta = self._make_release(
            'vBeta-abc', BundleRelease.Tier.BETA, is_current=True,
        )
        # A production-current bundle also exists; resolver must prefer
        # the env-selected tier (beta) over hardcoded production.
        self._make_release(
            'v125.0', BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        with patch.dict(os.environ, {'BUNDLE_DEFAULT_TIER': 'beta'}):
            url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, beta.url)

    def test_env_default_tier_blank_falls_back_to_production(self):
        # Empty env var means "no override" — keep production default.
        prod = self._make_release(
            'v125.0', BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        self._make_release(
            'vBeta-xyz', BundleRelease.Tier.BETA, is_current=True,
        )
        with patch.dict(os.environ, {'BUNDLE_DEFAULT_TIER': ''}):
            url = resolve_bundle_url(str(self.er.id))
        self.assertEqual(url, prod.url)


class BundleReleasePromoteTest(TestCase):
    """BundleRelease.promote() atomically demotes existing current row."""

    def setUp(self):
        # Wipe migration 0018 seed (see BundleResolverTest.setUp).
        BundleRelease.objects.all().delete()

    def test_promote_demotes_existing_current(self):
        old = BundleRelease.objects.create(
            version='v124', url='https://x/v124.tgz',
            tier=BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        new = BundleRelease.objects.create(
            version='v125', url='https://x/v125.tgz',
            tier=BundleRelease.Tier.BETA, is_current=False,
        )
        new.promote(BundleRelease.Tier.PRODUCTION)
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertFalse(old.is_current)
        self.assertTrue(new.is_current)
        self.assertEqual(new.tier, BundleRelease.Tier.PRODUCTION)

    def test_promote_idempotent(self):
        r = BundleRelease.objects.create(
            version='v125', url='https://x/v125.tgz',
            tier=BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        r.promote(BundleRelease.Tier.PRODUCTION)
        r.refresh_from_db()
        self.assertTrue(r.is_current)

    def test_unique_constraint_blocks_double_current(self):
        BundleRelease.objects.create(
            version='v124', url='https://x/v124.tgz',
            tier=BundleRelease.Tier.PRODUCTION, is_current=True,
        )
        from django.db import IntegrityError
        with self.assertRaises(IntegrityError):
            BundleRelease.objects.create(
                version='v125', url='https://x/v125.tgz',
                tier=BundleRelease.Tier.PRODUCTION, is_current=True,
            )
