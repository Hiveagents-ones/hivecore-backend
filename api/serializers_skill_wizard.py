"""Serializers for the Skill Wizard (G5 API 套 1)."""
from rest_framework import serializers

from execution.models import SkillCreatorSession


class SkillCreatorSessionSerializer(serializers.ModelSerializer):
    class Meta:
        model = SkillCreatorSession
        fields = [
            'id', 'status', 'history', 'materials',
            'draft_metadata', 'draft_skill_md_body',
            'published_skill_release', 'test_run_summary',
            'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'created_at', 'updated_at',
            'published_skill_release', 'test_run_summary',
        ]


class SkillCreatorTurnSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=10000)


class SkillCreatorPublishSerializer(serializers.Serializer):
    """Serializer for SkillCreatorSession publish request.

    Accepts the publish payload (version, is_public, price_credits, tags)
    from the Skill Wizard / Creator Platform. Validates field ranges and
    strips/dedupes tags before passing to the publish action.
    """
    version = serializers.CharField(max_length=64, default='v1')
    is_public = serializers.BooleanField(default=False)
    price_credits = serializers.IntegerField(
        min_value=0, max_value=100000, default=0,
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=32),
        max_length=8,
        default=list,
    )

    def validate_tags(self, value):
        """Strip whitespace, deduplicate, preserve order.

        Empty strings (after strip) are silently dropped.

        Args:
            value (`list[str]`):
                Tag list from request body.

        Returns:
            `list[str]`:
                Cleaned tags (≤8 items, ≤32 chars each — already enforced by
                ListField + child CharField).
        """
        seen = set()
        out = []
        for tag in value:
            t = tag.strip()
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out
