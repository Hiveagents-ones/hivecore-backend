# -*- coding: utf-8 -*-
"""Serializers for execution app."""
from django.db.models import Sum, Count
from rest_framework import serializers

from observability.models import UsageRecord
from .models import (
    ExecutionRound,
    AgentSelectionDecision,
    ExecutionArtifact,
    ExecutionLog,
    ExecutionProgress,
)


def round_usage_records(execution_round):
    """Return usage records that are explicitly scoped to one round.

    Legacy rows without a ``round_<uuid>_`` span cannot be attributed safely
    when projects contain overlapping or historical rounds, so callers must
    treat an empty queryset as zero usage instead of falling back to a whole
    project total.
    """
    return UsageRecord.objects.filter(
        tenant_id=execution_round.tenant_id,
        project_id=execution_round.project_id,
        span_id__startswith=f'round_{execution_round.id}_',
    )


class ExecutionProgressSerializer(serializers.ModelSerializer):
    """Serializer for execution progress."""

    class Meta:
        model = ExecutionProgress
        fields = [
            'current_phase',
            'current_agent',
            'current_task',
            'progress_percent',
            'completed_tasks',
            'total_tasks',
            'completed_requirements',
            'total_requirements',
            'current_requirement_id',
            'current_inner_round',
            'last_event',
            'last_event_data',
            'updated_at',
        ]


class ExecutionRoundListSerializer(serializers.ModelSerializer):
    """Serializer for execution round list view."""

    project_name = serializers.CharField(source='project.name', read_only=True)
    duration_seconds = serializers.FloatField(read_only=True)

    class Meta:
        model = ExecutionRound
        fields = [
            'id',
            'project',
            'project_name',
            'round_number',
            'status',
            'started_at',
            'completed_at',
            'duration_seconds',
            'total_tokens',
            'total_cost_usd',
            'created_at',
        ]


class ExecutionRoundDetailSerializer(serializers.ModelSerializer):
    """Serializer for execution round detail view."""

    project_name = serializers.CharField(source='project.name', read_only=True)
    duration_seconds = serializers.FloatField(read_only=True)
    progress = ExecutionProgressSerializer(read_only=True)

    # Override usage fields to use UsageRecord fallback
    total_tokens = serializers.SerializerMethodField()
    total_cost_usd = serializers.SerializerMethodField()
    total_llm_calls = serializers.SerializerMethodField()
    acceptance_report_url = serializers.SerializerMethodField()
    user_gate = serializers.SerializerMethodField()
    user_gate_history = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionRound
        fields = [
            'id',
            'project',
            'project_name',
            'round_number',
            'status',
            'user_gate',
            'user_gate_history',
            'started_at',
            'completed_at',
            'duration_seconds',
            'celery_task_id',
            'requirement_text',
            'options',
            'summary',
            'error_message',
            'total_tokens',
            'total_cost_usd',
            'total_llm_calls',
            'progress',
            # Requirement tracking fields
            'parsed_spec',
            'acceptance_map',
            'total_requirements',
            'passed_requirements',
            'failed_requirements',
            'acceptance_report_url',
            # User acceptance
            'user_acceptance',
            'user_feedback',
            'user_accepted_at',
            # Delivery manifest
            'delivery_manifest',
            # WorkSpace WorkDetail stats — Manager 写入的预估
            'estimated_duration_ms',
            'estimated_cost_usd',
            'created_at',
            'updated_at',
        ]

    def get_user_gate(self, obj) -> dict | None:
        """Return the pending confirmation request for waiting_user rounds.

        Reads ``ecs_context['user_gate']`` (written by
        ``ExecutionRound.mark_waiting_user``) so the frontend can
        re-hydrate the confirmation card after a page reload; cleared on
        resume, and suppressed here for non-waiting rounds.
        """
        if obj.status != 'waiting_user':
            return None
        return (obj.ecs_context or {}).get('user_gate') or None

    def get_user_gate_history(self, obj) -> list[dict]:
        """Expose immutable confirmation evidence to the orchestrator.

        A restarted container may miss the Redis reply event after Django has
        committed the answer and cleared the active slot.  The detail API is
        its durable recovery boundary, so return the append-only history even
        after the round leaves ``waiting_user``.
        """
        history = (obj.ecs_context or {}).get('user_gate_history') or []
        return history if isinstance(history, list) else []

    def get_acceptance_report_url(self, obj) -> str | None:
        """Get acceptance report CDN URL.

        Searches for acceptance/QA/validation report artifacts by multiple
        naming conventions, preferring non-empty files.

        Returns:
            `str | None`:
                CloudFront URL if stored in S3, artifact content API URL
                as fallback, or None if no report exists.
        """
        from django.db.models import Q

        candidates = obj.artifacts.filter(
            artifact_type='document',
        ).filter(
            Q(file_path__startswith='reports/acceptance_report_')
            | Q(file_name__icontains='validation-report')
            | Q(file_name__icontains='qa-report')
            | Q(file_name__icontains='QA-VALIDATION')
            | Q(file_name__icontains='acceptance_report')
        ).order_by('-size_bytes', '-created_at')

        for artifact in candidates:
            if artifact.s3_key and artifact.size_bytes > 0:
                from .storage import get_cloudfront_url
                return get_cloudfront_url(artifact.s3_key)
            if artifact.content:
                return f'/api/v1/execution/artifacts/{artifact.id}/content/'
        return None

    def _get_usage_stats(self, obj):
        """Get usage stats from records explicitly scoped to this round.

        Stored round fields remain authoritative when non-zero.  For a zero
        field, scoped records provide a best-effort fallback; unscoped legacy
        project records intentionally produce zero because their round cannot
        be identified safely.
        """
        if not hasattr(self, '_usage_stats_cache'):
            self._usage_stats_cache = {}

        if obj.id not in self._usage_stats_cache:
            stats = {}
            if obj.project_id and obj.tenant_id:
                try:
                    stats = round_usage_records(obj).aggregate(
                        total_tokens=Sum('total_tokens'),
                        total_cost=Sum('cost_usd'),
                        total_calls=Count('id'),
                    )
                except Exception:
                    pass
            self._usage_stats_cache[obj.id] = stats

        return self._usage_stats_cache[obj.id]

    def get_total_tokens(self, obj):
        """Get total tokens with UsageRecord fallback."""
        if obj.total_tokens:
            return obj.total_tokens
        stats = self._get_usage_stats(obj)
        return stats.get('total_tokens') or 0

    def get_total_cost_usd(self, obj):
        """Get total cost in CNY with UsageRecord fallback."""
        if obj.total_cost_usd:
            return float(obj.total_cost_usd)
        stats = self._get_usage_stats(obj)
        return float(stats.get('total_cost') or 0)

    def get_total_llm_calls(self, obj):
        """Get total LLM calls with UsageRecord fallback."""
        if obj.total_llm_calls:
            return obj.total_llm_calls
        stats = self._get_usage_stats(obj)
        return stats.get('total_calls') or 0


class ExecutionStartSerializer(serializers.Serializer):
    """Serializer for starting execution."""

    requirement = serializers.CharField(required=True, help_text='Requirement text')
    max_rounds = serializers.IntegerField(default=99, min_value=1, max_value=99)
    parallel = serializers.BooleanField(default=True)
    pr_mode = serializers.BooleanField(default=True)
    skip_validation = serializers.BooleanField(default=False)
    edit_mode = serializers.BooleanField(default=False)


class AgentSelectionDecisionListSerializer(serializers.ModelSerializer):
    """Serializer for agent selection decision list view."""

    class Meta:
        model = AgentSelectionDecision
        fields = [
            'id',
            'agent',
            'agent_name',
            's_base_score',
            'requirement_fit_score',
            'total_score',
            'is_selected',
            'is_cold_start',
            'decision_source',
            'selection_order',
            'created_at',
        ]


class AgentSelectionDecisionSerializer(serializers.ModelSerializer):
    """Serializer for agent selection decision detail view."""

    class Meta:
        model = AgentSelectionDecision
        fields = [
            'id',
            'execution_round',
            'agent',
            'agent_name',
            's_base_score',
            'requirement_fit_score',
            'total_score',
            'scoring_breakdown',
            'requirement_fit_matched',
            'requirement_fit_missing',
            'requirement_fit_partial',
            'requirement_fit_rationales',
            'is_cold_start',
            'cold_start_slot_reserved',
            'risk_notes',
            'is_selected',
            'decision_source',
            'reasons',
            'role_assigned',
            'selection_order',
            'batch_index',
            'created_at',
        ]


class AgentSelectionDecisionCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating agent selection decisions from AgentScope."""

    agent_id = serializers.CharField(required=False, allow_null=True, write_only=True)

    class Meta:
        model = AgentSelectionDecision
        fields = [
            'execution_round',
            'agent',
            'agent_id',
            'agent_name',
            's_base_score',
            'requirement_fit_score',
            'total_score',
            'scoring_breakdown',
            'requirement_fit_matched',
            'requirement_fit_missing',
            'requirement_fit_partial',
            'requirement_fit_rationales',
            'is_cold_start',
            'cold_start_slot_reserved',
            'risk_notes',
            'is_selected',
            'decision_source',
            'reasons',
            'role_assigned',
            'selection_order',
            'batch_index',
        ]

    def create(self, validated_data):
        """Create selection decision, resolving agent by agent_id if needed."""
        from api.models import Agent

        agent_id = validated_data.pop('agent_id', None)

        # If agent_id is provided but agent is not, try to find the agent
        if agent_id and not validated_data.get('agent'):
            try:
                agent = Agent.objects.get(pk=agent_id)
                validated_data['agent'] = agent
            except Agent.DoesNotExist:
                pass  # Agent may be dynamically spawned, just save the name

        return super().create(validated_data)


class ExecutionArtifactListSerializer(serializers.ModelSerializer):
    """Serializer for artifact list view."""

    download_url = serializers.SerializerMethodField()
    storage_type = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionArtifact
        fields = [
            'id',
            'artifact_type',
            'file_path',
            'file_name',
            'language',
            'size_bytes',
            'change_type',
            'additions',
            'deletions',
            'author_agent_name',
            'storage_type',
            'download_url',
            'created_at',
        ]

    def get_storage_type(self, obj) -> str:
        """Get storage type (s3 or database)."""
        return 's3' if obj.s3_key else 'database'

    def get_download_url(self, obj) -> str | None:
        """Get CloudFront URL for S3-stored artifacts."""
        if obj.s3_key:
            from .storage import get_cloudfront_url
            return get_cloudfront_url(obj.s3_key)
        return None


class ExecutionArtifactDetailSerializer(serializers.ModelSerializer):
    """Serializer for artifact detail view with content."""

    generated_by_agent_name = serializers.CharField(
        source='generated_by_agent.name',
        read_only=True,
        allow_null=True,
    )
    download_url = serializers.SerializerMethodField()
    storage_type = serializers.SerializerMethodField()

    class Meta:
        model = ExecutionArtifact
        fields = [
            'id',
            'execution_round',
            'artifact_type',
            'file_path',
            'file_name',
            'language',
            'content',
            'content_hash',
            'size_bytes',
            'change_type',
            'additions',
            'deletions',
            'author_agent_name',
            's3_key',
            'storage_type',
            'download_url',
            'generated_by_agent',
            'generated_by_agent_name',
            'created_at',
            'updated_at',
        ]

    def get_storage_type(self, obj) -> str:
        """Get storage type (s3 or database)."""
        return 's3' if obj.s3_key else 'database'

    def get_download_url(self, obj) -> str | None:
        """Get CloudFront URL for S3-stored artifacts."""
        if obj.s3_key:
            from .storage import get_cloudfront_url
            return get_cloudfront_url(obj.s3_key)
        return None


class ExecutionLogSerializer(serializers.ModelSerializer):
    """Serializer for execution log."""

    agent_name = serializers.CharField(source='agent.name', read_only=True, allow_null=True)

    class Meta:
        model = ExecutionLog
        fields = [
            'id',
            'level',
            'message',
            'metadata',
            'agent',
            'agent_name',
            'source',
            'timestamp',
        ]


# ============== Suggest Agents Serializers ==============


class RequirementItemSerializer(serializers.Serializer):
    """Serializer for a single requirement item."""

    id = serializers.CharField(required=True, help_text='Requirement ID')
    content = serializers.CharField(required=True, help_text='Requirement content')
    tags = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text='Optional tags for this requirement',
    )
    type = serializers.ChoiceField(
        choices=['requirement', 'constraint', 'preference', 'delivery_standard'],
        required=False,
        default='requirement',
        help_text='Requirement type: requirement, constraint, or preference',
    )
    role = serializers.CharField(
        required=False,
        default='',
        help_text='Assigned role name (e.g. 前端开发)',
    )


class AgentSuggestionSerializer(serializers.Serializer):
    """Serializer for a single agent suggestion (legacy format)."""

    role = serializers.CharField(help_text='Agent role identifier')
    agent_id = serializers.CharField(help_text='Unique agent identifier')
    name = serializers.CharField(help_text='Agent display name')
    description = serializers.CharField(help_text='Agent description')
    tags = serializers.ListField(
        child=serializers.CharField(),
        help_text='Agent tags',
    )
    domains = serializers.ListField(
        child=serializers.CharField(),
        help_text='Agent domains',
    )
    parent_domain = serializers.CharField(
        allow_null=True,
        required=False,
        help_text='Parent domain',
    )
    system_prompt = serializers.CharField(
        allow_null=True,
        required=False,
        help_text='Agent system prompt',
    )


class MetasoAgentSerializer(serializers.Serializer):
    """Serializer for Metaso-generated agent spec (planned, not yet in library)."""

    agent_id = serializers.CharField(help_text='Temporary agent ID (e.g., metaso_frontend_xxx)')
    name = serializers.CharField(help_text='Agent display name')
    description = serializers.CharField(help_text='Agent description')
    tags = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text='Agent tags',
    )
    domains = serializers.ListField(
        child=serializers.CharField(),
        help_text='Agent domains',
    )
    parent_domain = serializers.CharField(
        allow_null=True,
        required=False,
        help_text='Parent domain',
    )
    system_prompt = serializers.CharField(
        allow_null=True,
        required=False,
        help_text='Agent system prompt',
    )
    estimated_score = serializers.FloatField(help_text='Estimated score for this agent')
    assigned_requirements = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text='List of requirement IDs assigned to this agent role',
    )
    priority = serializers.CharField(
        required=False,
        default='medium',
        help_text='Priority level: high/medium/low',
    )
    search_query = serializers.CharField(
        required=False,
        default='',
        allow_blank=True,
        help_text='Search query for building knowledge base',
    )
    mcp_configs = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
        help_text='MCP server configurations for this agent (from Smithery)',
    )
    mcp_search_queries = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text='LLM-generated MCP search keywords for deferred search',
    )
    skills_search_queries = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text='LLM-generated skills search keywords for deferred search',
    )
    skill_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text='External Agent Skill IDs (format: owner/repo@skill-name)',
    )


class LibraryAgentSerializer(serializers.Serializer):
    """Serializer for library agent (existing agent in database)."""

    agent_id = serializers.IntegerField(help_text='Agent ID in database')
    name = serializers.CharField(help_text='Agent display name')
    avatar = serializers.CharField(allow_blank=True, help_text='Agent avatar URL')
    duty = serializers.CharField(allow_blank=True, required=False, help_text='Agent duty/role')
    detail = serializers.CharField(allow_blank=True, required=False, help_text='Agent detail')
    cost_per_min = serializers.FloatField(required=False, help_text='Cost per minute')
    score = serializers.FloatField(help_text='Computed score for this agent')


class RoleSuggestionSerializer(serializers.Serializer):
    """Serializer for role suggestion with both Metaso and library agents."""

    role = serializers.CharField(help_text='Role/position name')
    metaso_agent = MetasoAgentSerializer(help_text='Metaso-generated agent spec')
    library_agent = LibraryAgentSerializer(
        allow_null=True,
        required=False,
        help_text='Best matching library agent (null if none found)',
    )
    default_is_metaso = serializers.BooleanField(
        help_text='True if Metaso agent has higher score and should be default',
    )
    default_agent_id = serializers.CharField(
        help_text='ID of the default selected agent (Metaso temp ID or library agent ID)',
    )


class RankedAgentSerializer(serializers.Serializer):
    """Serializer for a ranked agent candidate."""

    agent_id = serializers.CharField(help_text='Agent ID (Metaso temp ID or library ID)')
    is_metaso = serializers.BooleanField(help_text='True if this is a Metaso agent')
    name = serializers.CharField(help_text='Agent display name')
    avatar = serializers.CharField(allow_blank=True, help_text='Agent avatar URL')
    duty = serializers.CharField(allow_blank=True, help_text='Agent duty/role')
    detail = serializers.CharField(allow_blank=True, help_text='Agent detail')
    cost_per_min = serializers.FloatField(help_text='Cost per minute')
    total_score = serializers.FloatField(help_text='Total combined score')
    s_base_score = serializers.FloatField(help_text='Static base score')
    requirement_fit_score = serializers.FloatField(help_text='Requirement fit score')


# ============ Create Metaso Agent Serializers ============

class CreateMetasoAgentRequestSerializer(serializers.Serializer):
    """Serializer for create-metaso-agent request."""

    spec = MetasoAgentSerializer(help_text='Metaso agent specification')
    project_id = serializers.IntegerField(help_text='Project ID to associate with')


class BatchCreateMetasoAgentItemSerializer(serializers.Serializer):
    """Serializer for a single item in batch create-metaso-agent request."""

    role = serializers.CharField(help_text='Role name for this agent')
    spec = MetasoAgentSerializer(help_text='Metaso agent specification')


class BatchCreateMetasoAgentRequestSerializer(serializers.Serializer):
    """Serializer for batch create-metaso-agent request."""

    project_id = serializers.IntegerField(help_text='Project ID to associate with')
    agents = serializers.ListField(
        child=BatchCreateMetasoAgentItemSerializer(),
        help_text='List of agents to create',
    )


class BatchCreateMetasoAgentResultSerializer(serializers.Serializer):
    """Serializer for a single result in batch create-metaso-agent response."""

    role = serializers.CharField(help_text='Role name')
    agent_id = serializers.IntegerField(help_text='Created agent ID')
    success = serializers.BooleanField(help_text='Whether creation succeeded')
    error = serializers.CharField(allow_null=True, required=False, help_text='Error message if failed')


class BatchCreateMetasoAgentResponseSerializer(serializers.Serializer):
    """Serializer for batch create-metaso-agent response."""

    results = serializers.ListField(
        child=BatchCreateMetasoAgentResultSerializer(),
        help_text='List of creation results',
    )
    success_count = serializers.IntegerField(help_text='Number of successful creations')
    error_count = serializers.IntegerField(help_text='Number of failed creations')


# ============ Avatar Generation Serializers ============

class AvatarGenerationRequestSerializer(serializers.Serializer):
    """Serializer for avatar generation request."""

    agents = serializers.ListField(
        child=serializers.DictField(),
        help_text='List of agents needing avatars, each with agent_id, name, description',
    )
    style = serializers.ChoiceField(
        choices=['professional', 'cartoon', 'pixel', '3d'],
        default='professional',
        help_text='Avatar style: professional, cartoon, pixel, or 3d',
    )


class AvatarResultSerializer(serializers.Serializer):
    """Serializer for a single avatar generation result."""

    agent_id = serializers.CharField(help_text='Agent identifier')
    avatar_url = serializers.CharField(
        allow_null=True,
        help_text='URL to generated avatar image',
    )
    error = serializers.CharField(
        allow_null=True,
        help_text='Error message if generation failed',
    )


class AvatarGenerationResponseSerializer(serializers.Serializer):
    """Serializer for avatar generation response."""

    results = serializers.ListField(
        child=AvatarResultSerializer(),
        help_text='List of avatar generation results',
    )
    success_count = serializers.IntegerField(help_text='Number of successful generations')
    error_count = serializers.IntegerField(help_text='Number of failed generations')


class ScheduledRoundSerializer(serializers.ModelSerializer):
    """Serializer for :class:`execution.models.ScheduledRound` CRUD.

    ``next_run_at`` is optional on create (defaults to now, so the next
    Beat tick may fire immediately); dispatch bookkeeping fields are
    read-only. ``project`` must belong to the request tenant — enforced
    in :meth:`validate_project` to block cross-tenant scheduling.
    """

    next_run_at = serializers.DateTimeField(required=False)

    class Meta:
        from .models import ScheduledRound as _SR
        model = _SR
        fields = [
            'id', 'project', 'name', 'requirement_template', 'options',
            'interval_minutes', 'enabled', 'next_run_at',
            'last_round_id', 'consecutive_failures',
            'max_consecutive_failures', 'bundle_version',
            'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'last_round_id', 'consecutive_failures',
            'bundle_version', 'created_at', 'updated_at',
        ]

    def validate_interval_minutes(self, value):
        """Floor the firing interval at 30 minutes (Beat runs every 5)."""
        if value < 30:
            raise serializers.ValidationError(
                'interval_minutes must be at least 30',
            )
        return value

    def validate_project(self, project):
        """Reject projects outside the request tenant."""
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None) if request else None
        if tenant is not None and project.tenant_id != tenant.id:
            raise serializers.ValidationError(
                'project does not belong to the current tenant',
            )
        return project

    def create(self, validated_data):
        """Default ``next_run_at`` to now when the client omits it."""
        from django.utils import timezone
        validated_data.setdefault('next_run_at', timezone.now())
        return super().create(validated_data)
