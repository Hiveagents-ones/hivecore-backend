"""Serializers for the SkillProposal API (P-G.4 Task 4).

Three serializers:
  * :class:`SkillProposalSerializer` — read / list / detail.
  * :class:`SkillProposalCreateSerializer` — orchestrator POST body.
  * :class:`SkillProposalDecideSerializer` — user POST body to ``/decide/``.

Source reference: :class:`execution.models.SkillProposal`
(``execution/models.py:1386``).
"""

from rest_framework import serializers

from execution.models import SkillProposal


class SkillProposalSerializer(serializers.ModelSerializer):
    """Read serializer for :class:`execution.models.SkillProposal`."""

    class Meta:
        model = SkillProposal
        fields = [
            'id', 'round', 'round_seq', 'status',
            'proposed_skills', 'final_skills',
            'auto_created_skills',  # P-G.5
            'requested_at', 'decided_at', 'decided_by',
        ]
        read_only_fields = [
            'id', 'status', 'final_skills',
            'requested_at', 'decided_at', 'decided_by',
        ]


class SkillProposalCreateSerializer(serializers.ModelSerializer):
    """Write serializer used only by orchestrator-side POST."""

    class Meta:
        model = SkillProposal
        fields = ['round_seq', 'proposed_skills', 'auto_created_skills']  # P-G.5

    def validate_proposed_skills(self, value):
        """Ensure ``proposed_skills`` is a list of objects with ``name``."""
        if not isinstance(value, list):
            raise serializers.ValidationError('Must be a list.')
        for item in value:
            if not isinstance(item, dict) or 'name' not in item:
                raise serializers.ValidationError(
                    'Each item must be an object with at least "name".',
                )
        return value


class SkillProposalDecideSerializer(serializers.Serializer):
    """Decide endpoint body.

    ``final_skills`` is the user's authoritative list. An empty list
    means "reject"; a non-empty list means "approve (possibly edited)".
    """

    final_skills = serializers.ListField(
        child=serializers.CharField(max_length=128),
        allow_empty=True,
    )
