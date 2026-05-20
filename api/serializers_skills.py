"""Serializers for the skill catalog API (P-G.4 Task 3).

Kept in a sibling module rather than a ``serializers/`` subpackage to
avoid restructuring the existing 1k-line ``api/serializers.py`` (which is
re-exported across the codebase via ``from api.serializers import ...``).
"""
from rest_framework import serializers

from execution.models import SkillRelease
from orchestration.preview_builder.artifact_uploader import sign_existing_key


class SkillCatalogSerializer(serializers.ModelSerializer):
    """Read-only serializer for the skill catalog endpoint.

    Exposes fields useful for both the proposal UI and the R4 LLM's
    catalog-vs-create decision. Hides OSS keys, sha256, and other
    operational fields.

    ``quality_score`` / ``preview_md`` / ``test_run_summary`` /
    ``scenarios_dump`` are surfaced so R4 LLM can prefer high-quality
    experimental skills over creating yet another duplicate.

    ``preview_html_url`` is a :class:`~rest_framework.fields.SerializerMethodField`
    that auto-refreshes the signed URL when it is expired or about to
    expire (5-minute buffer).  The refresh mutates ``obj`` and persists
    the new URL + expiry to the database as a side-effect.
    """

    is_platform = serializers.SerializerMethodField()
    preview_html_url = serializers.SerializerMethodField()

    class Meta:
        model = SkillRelease
        fields = [
            'id', 'name', 'version', 'tier',
            'hivecore_type', 'hivecore_tier',
            'description_short', 'est_cost_cny',
            'for_templates', 'is_platform',
            # Phase 2 stage-2 redesign: surface evaluation metadata so
            # consumers (UI, R4 LLM) can pick based on quality.
            'quality_score', 'preview_md',
            'test_run_summary', 'scenarios_dump',
            'evaluated_at',
            'preview_html_url',
            'benchmark',
            # 波 1 Task 5
            'price_credits', 'tags', 'is_public',
        ]
        read_only_fields = fields

    def get_is_platform(self, obj: SkillRelease) -> bool:
        """True for platform-provided skills.

        Delegates to :attr:`SkillRelease.is_platform` so the predicate
        (no ``author_user`` AND no ``created_by_tenant``) has a single
        definition shared with the proposal builder.
        """
        return obj.is_platform

    def get_preview_html_url(self, obj: SkillRelease) -> str:
        """Return signed preview HTML URL, refreshing when expired.

        If ``preview_oss_key`` is absent (legacy rows) the stored value
        (possibly empty) is returned as-is.  When the signature is
        expired or will expire within 5 minutes, a new signed URL is
        obtained and persisted to the database.

        Args:
            obj (`SkillRelease`):
                The skill release instance being serialized.

        Returns:
            `str`:
                A valid (not-yet-expired) signed URL, or ``''`` for rows
                that have no preview OSS key.
        """
        import datetime as _dt
        from django.utils import timezone

        _UTC = _dt.timezone.utc

        if not obj.preview_oss_key:
            return obj.preview_html_url or ''

        # Normalise stored expiry to aware datetime for comparison.
        expiry = obj.preview_signed_until
        if expiry is not None and timezone.is_naive(expiry):
            expiry = expiry.replace(tzinfo=_UTC)

        now_aware = timezone.now()
        buffer = _dt.timedelta(minutes=5)

        if expiry is None or expiry <= now_aware + buffer:
            signed = sign_existing_key(obj.preview_oss_key)
            new_url = signed['url']
            new_expiry = signed['url_expires_at']
            # sign_existing_key returns naive UTC — make aware for storage.
            if timezone.is_naive(new_expiry):
                new_expiry = new_expiry.replace(tzinfo=_UTC)
            obj.preview_html_url = new_url
            obj.preview_signed_until = new_expiry
            obj.save(update_fields=['preview_html_url', 'preview_signed_until'])

        return obj.preview_html_url
