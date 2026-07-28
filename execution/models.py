# -*- coding: utf-8 -*-
"""Execution models for tracking project execution state."""
import hashlib
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from tenants.mixins import TenantModelMixin


class ExecutionRound(TenantModelMixin):
    """A single execution round of a project.

    Represents one complete cycle of agent execution, from start to completion.
    A project may have multiple rounds (retries, iterations).
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('running', 'Running'),
        ('waiting_user', 'Waiting for User'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ]
    TERMINAL_STATUSES = ('completed', 'failed', 'cancelled')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        'api.Project',
        on_delete=models.CASCADE,
        related_name='execution_rounds',
    )

    # Round tracking
    round_number = models.IntegerField(default=1)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    # Timing
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    # Celery task tracking
    celery_task_id = models.CharField(max_length=255, blank=True, db_index=True)

    # Input
    requirement_text = models.TextField(blank=True, help_text='The requirement text for this execution')

    # Execution options
    options = models.JSONField(default=dict, help_text='Execution options (max_rounds, parallel, etc.)')

    # Results
    summary = models.TextField(blank=True, help_text='Execution summary')
    error_message = models.TextField(blank=True)

    # Aggregated stats (updated during execution)
    total_tokens = models.IntegerField(default=0)
    total_cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    total_llm_calls = models.IntegerField(default=0)

    # ============ 任务分片新增字段 ============
    # 内部轮次管理（区别于 round_number 是用户可见的轮次）
    current_inner_round = models.IntegerField(default=0, help_text='Current inner round number for task sharding')
    total_inner_rounds = models.IntegerField(default=0, help_text='Total completed inner rounds')

    # ============ Per-Tool-Call 架构新增字段 ============
    # ECS 容器上下文（整个项目执行期间保持运行）
    ecs_context = models.JSONField(
        null=True, blank=True,
        help_text='ECS container context: {"task_arn": "...", "workspace": "/workspace"}'
    )
    # 执行阶段（用于任务协调）
    execution_phase = models.CharField(
        max_length=30, default='pending',
        help_text='Current execution phase: pending, ecs_starting, agents_running, finalizing'
    )
    # TaskGraph 状态（用于跨任务协调 Agent 执行）
    task_graph_state = models.JSONField(
        null=True, blank=True,
        help_text='TaskGraph state: {nodes: [...], topological_order: [...], completed_nodes: [...]}'
    )

    # Spec 缓存（避免重复解析）
    parsed_spec = models.JSONField(null=True, blank=True, help_text='Parsed requirement specification')
    acceptance_map = models.JSONField(null=True, blank=True, help_text='Acceptance criteria map')

    # ============ 信息收集阶段新增字段 ============
    # 三阶段架构（信息收集-决策-执行）中存储收集到的信息
    gathered_information = models.JSONField(
        null=True, blank=True,
        help_text='信息收集阶段通过 MCP 获取的信息，供 Agent 决策时使用'
    )

    # 汇总统计
    total_requirements = models.IntegerField(default=0, help_text='Total number of requirements')
    passed_requirements = models.IntegerField(default=0, help_text='Number of passed requirements')
    failed_requirements = models.IntegerField(default=0, help_text='Number of failed requirements')

    # WorkSpace WorkDetail "预计耗时/预计费用" — written by Manager when
    # the TaskGraph is materialized; updated as tasks complete/fail so
    # the UI can show drift.
    estimated_duration_ms = models.BigIntegerField(
        default=0, help_text='Estimated total runtime in milliseconds',
    )
    estimated_cost_usd = models.DecimalField(
        max_digits=10, decimal_places=6, default=0,
        help_text='Estimated total cost in USD (sum of per-agent estimates)',
    )

    # ============ 用户验收 ============
    USER_ACCEPTANCE_CHOICES = [
        ('pending', 'Pending'),
        ('accepted', 'Accepted'),
        ('rejected', 'Rejected'),
    ]
    user_acceptance = models.CharField(
        max_length=20, choices=USER_ACCEPTANCE_CHOICES, default='pending',
        help_text='User acceptance status for delivery',
    )
    user_feedback = models.TextField(
        blank=True,
        help_text='User feedback on the delivery',
    )
    user_accepted_at = models.DateTimeField(null=True, blank=True)

    # Delivery manifest — LLM-analyzed user-facing deliverables
    delivery_manifest = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            'LLM-analyzed delivery manifest for user-facing display. '
            'Two-layer structure: deliverables[] → items[]. '
            'Status: pending | analyzing | analyzed | failed.'
        ),
    )

    # ============ ECS 持续计费 ============
    ecs_last_billed_at = models.DateTimeField(
        null=True, blank=True,
        help_text='Last time ECS container cost was billed (for periodic billing)',
    )

    # ============ Bundle pinning ============
    # Pin this round to a specific BundleRelease.version. Empty = use
    # current production release (BundleRelease.objects.filter(tier=production,
    # is_current=True)). Populated by test fire scripts to isolate beta/
    # experimental bundles without affecting production rounds.
    bundle_version = models.CharField(
        max_length=64, blank=True, default='',
        help_text='BundleRelease.version to pin this round to (empty=current production)',
    )

    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['project', 'round_number']),
            models.Index(fields=['status']),
            models.Index(fields=['celery_task_id']),
        ]

    def __str__(self):
        return f"Round #{self.round_number} for {self.project.name} ({self.status})"

    def start(self):
        """Mark the round as started."""
        self.status = 'running'
        self.started_at = timezone.now()
        self.save(update_fields=['status', 'started_at', 'updated_at'])
        self._sync_project_snapshot()

    def complete(self, summary=''):
        """Mark a non-terminal round as completed exactly once."""
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if current.status in self.TERMINAL_STATUSES:
                self.refresh_from_db()
                return False
            current.status = 'completed'
            current.completed_at = timezone.now()
            current.summary = summary
            current.save(update_fields=[
                'status', 'completed_at', 'summary', 'updated_at',
            ])
        self.refresh_from_db()
        self._sync_project_snapshot()
        self._queue_status_sms('已交付')
        return True

    def fail(self, error_message):
        """Mark a non-terminal round as failed exactly once."""
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if current.status in self.TERMINAL_STATUSES:
                self.refresh_from_db()
                return False
            current.status = 'failed'
            current.completed_at = timezone.now()
            current.error_message = error_message
            current.save(update_fields=[
                'status', 'completed_at', 'error_message', 'updated_at',
            ])
        self.refresh_from_db()
        self._sync_project_snapshot()
        self._queue_status_sms('执行失败')
        return True

    def cancel(self):
        """Cancel without overwriting another terminal state."""
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if current.status in self.TERMINAL_STATUSES:
                self.refresh_from_db()
                return False
            current.status = 'cancelled'
            current.completed_at = timezone.now()
            current.execution_phase = 'cancelled'
            update_fields = [
                'status', 'completed_at', 'execution_phase', 'updated_at',
            ]
            ctx = dict(current.ecs_context or {})
            if ctx.pop('user_gate', None) is not None:
                current.ecs_context = ctx
                update_fields.append('ecs_context')
            current.save(update_fields=update_fields)
        self.refresh_from_db()
        self._sync_project_snapshot()
        return True

    def mark_waiting_user(self, gate: dict | None = None):
        """Mark the round as waiting for a user decision (P3 user-gate).

        Set when an agent invokes the ``request_confirmation`` MCP tool and
        the orchestrator detects the blocked task.  Billing continues while
        the round waits; a periodic sweeper fails it out if the user never
        replies (see ``orchestration.tasks.check_stale_executions``).

        Args:
            gate (`dict | None`, optional):
                Confirmation-request metadata (``question`` / ``agent_id`` /
                ``task_id`` / ``request_id``). Persisted under
                ``ecs_context['user_gate']`` so a page reload can re-hydrate
                the confirmation card (the SSE event alone is ephemeral).
        """
        was_waiting = self.status == 'waiting_user'
        self.status = 'waiting_user'
        update_fields = ['status', 'updated_at']
        if gate:
            ctx = dict(self.ecs_context or {})
            question = str(gate.get('question', ''))[:2000]
            question_digest = str(gate.get('question_digest', '')).strip()
            if not question_digest:
                question_digest = hashlib.sha256(
                    question.encode('utf-8')
                ).hexdigest()
            ctx['user_gate'] = {
                'execution_round_id': str(self.id),
                'scope': str(gate.get('scope', 'task_runtime'))[:64],
                'state': 'pending',
                'question': question,
                'question_digest': question_digest,
                'agent_id': str(gate.get('agent_id', ''))[:100],
                'task_id': str(gate.get('task_id', ''))[:100],
                'request_id': str(gate.get('request_id', ''))[:100],
                'requested_at': timezone.now().isoformat(),
            }
            self.ecs_context = ctx
            update_fields.append('ecs_context')
        self.save(update_fields=update_fields)
        self._sync_project_snapshot()
        if not was_waiting:
            self._queue_status_sms('等待您确认')

    def _sync_project_snapshot(self):
        """Mirror this round's status into ``Project.execution_snapshot``.

        The project list serializer reads ``execution_snapshot`` straight
        from the DB, and before this hook only the delivery pipeline ever
        wrote it — so list-level states (waiting_user badges in particular)
        were invisible. Merge-updates the ``status`` / ``round_number`` keys
        and preserves everything else. Best-effort: never raises.
        """
        try:
            from api.models import Project
            project = Project.objects.filter(id=self.project_id).first()
            if project is None:
                return
            snapshot = dict(project.execution_snapshot or {})
            snapshot['status'] = self.status
            snapshot['round_number'] = self.round_number
            Project.objects.filter(id=self.project_id).update(
                execution_snapshot=snapshot,
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'execution_snapshot sync failed for round=%s', self.id,
            )

    def _queue_status_sms(self, status_text):
        """Best-effort SMS notify on state transitions (P3 offline notify).

        Never raises — notification failure must not break the round
        state machine. Delivery is delegated to
        :func:`observability.sms_notify.queue_round_status_sms`, which
        no-ops when Tencent SMS is not configured (tests/dev).
        """
        try:
            from observability.sms_notify import queue_round_status_sms
            queue_round_status_sms(self, status_text)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'status SMS queue failed for round=%s', self.id,
            )

    def resume_from_waiting(self):
        """Resume a waiting_user round back to running after a user reply.

        Called by the ``user_gate_reply`` action once the answer has been
        published to the execution channel; the agent's board loop is woken
        by the orchestrator forwarding the reply to the sidecar.
        """
        self.status = 'running'
        update_fields = ['status', 'updated_at']
        ctx = dict(self.ecs_context or {})
        if ctx.pop('user_gate', None) is not None:
            self.ecs_context = ctx
            update_fields.append('ecs_context')
        self.save(update_fields=update_fields)
        self._sync_project_snapshot()

    def record_user_gate_reply(self, answer: str) -> dict:
        """Persist one immutable reply for the current active user gate.

        The caller is responsible for holding the row lock and verifying the
        request identity.  Keeping the history in ``ecs_context`` avoids a
        migration while preserving evidence for acceptance.
        """
        ctx = dict(self.ecs_context or {})
        gate = dict(ctx.get('user_gate') or {})
        entry = {
            **gate,
            'event': 'replied',
            'state': 'approved' if answer == 'yes' else 'rejected',
            'answer': answer,
            'replied_at': timezone.now().isoformat(),
        }
        history = list(ctx.get('user_gate_history') or [])
        history.append(entry)
        ctx['user_gate_history'] = history
        self.ecs_context = ctx
        self.save(update_fields=['ecs_context', 'updated_at'])
        return entry

    def update_stats(self, tokens=0, cost=0, llm_calls=0):
        """Update aggregated stats."""
        self.total_tokens += tokens
        self.total_cost_usd += cost
        self.total_llm_calls += llm_calls
        self.save(update_fields=['total_tokens', 'total_cost_usd', 'total_llm_calls', 'updated_at'])

    @property
    def duration_seconds(self):
        """Get execution duration in seconds."""
        if not self.started_at:
            return None
        end = self.completed_at or timezone.now()
        return (end - self.started_at).total_seconds()


# ============ Task Sharding 模型 (保留以兼容现有数据库) ============
# 注意: RequirementExecution 模型已废弃，仅保留以避免数据库迁移问题
# HiveCore 模式不使用这些模型

class RequirementExecution(TenantModelMixin):
    """Execution state for a single requirement (已废弃).

    注意: 此模型已废弃，仅保留以避免数据库迁移问题。
    HiveCore 模式不使用此模型。
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),       # Waiting to be executed
        ('scheduled', 'Scheduled'),   # Celery task scheduled
        ('running', 'Running'),       # Currently executing
        ('completed', 'Completed'),   # Execution finished (may or may not pass)
        ('failed', 'Failed'),         # Execution failed (exception)
        ('skipped', 'Skipped'),       # Skipped (dependency not met)
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Relationships
    execution_round = models.ForeignKey(
        ExecutionRound,
        on_delete=models.CASCADE,
        related_name='requirement_executions',
    )

    # Requirement identification
    requirement_id = models.CharField(max_length=50, db_index=True, help_text='e.g., REQ-001')
    requirement_content = models.TextField(help_text='Requirement description')
    requirement_type = models.CharField(max_length=50, blank=True, help_text='e.g., backend, frontend, database')

    # Round tracking (inner rounds for task sharding)
    inner_round_number = models.IntegerField(default=1, help_text='Inner round number for retries')
    attempt_number = models.IntegerField(default=1, help_text='Attempt number within this round')

    # Status
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    celery_task_id = models.CharField(max_length=255, blank=True, db_index=True)

    # Dependencies
    depends_on = models.JSONField(default=list, help_text='List of requirement IDs this depends on')

    # Execution results
    blueprint = models.JSONField(null=True, blank=True, help_text='Blueprint design result')
    code_result = models.JSONField(null=True, blank=True, help_text='Code generation result')
    qa_result = models.JSONField(null=True, blank=True, help_text='QA acceptance result')
    validation_result = models.JSONField(null=True, blank=True, help_text='Code validation result')

    # QA statistics
    acceptance_criteria_total = models.IntegerField(default=0, help_text='Total acceptance criteria')
    acceptance_criteria_passed = models.IntegerField(default=0, help_text='Passed acceptance criteria')
    pass_rate = models.FloatField(default=0.0, help_text='Pass rate (0.0 - 1.0)')
    is_passed = models.BooleanField(default=False, help_text='Whether requirement passed (pass_rate >= threshold)')

    # Modified files
    modified_files = models.JSONField(default=list, help_text='List of files modified by this requirement')

    # Token/Cost statistics
    tokens_used = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    llm_calls = models.IntegerField(default=0)

    # Error information
    error_message = models.TextField(blank=True)
    error_traceback = models.TextField(blank=True)

    # Timing
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['inner_round_number', 'requirement_id']
        indexes = [
            models.Index(fields=['execution_round', 'inner_round_number']),
            models.Index(fields=['execution_round', 'status']),
            models.Index(fields=['requirement_id']),
            models.Index(fields=['celery_task_id']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['execution_round', 'requirement_id', 'inner_round_number'],
                name='unique_req_per_inner_round'
            )
        ]

    def __str__(self):
        return f"{self.requirement_id} (Round {self.inner_round_number}, {self.status})"

    def start(self):
        """Mark as started."""
        self.status = 'running'
        self.started_at = timezone.now()
        self.save(update_fields=['status', 'started_at', 'updated_at'])

    def complete(self, passed: bool, pass_rate: float = 0.0):
        """Mark as completed."""
        self.status = 'completed'
        self.completed_at = timezone.now()
        self.is_passed = passed
        self.pass_rate = pass_rate
        self.save(update_fields=[
            'status', 'completed_at', 'is_passed', 'pass_rate', 'updated_at'
        ])

    def fail(self, error_message: str, traceback: str = ''):
        """Mark as failed."""
        self.status = 'failed'
        self.completed_at = timezone.now()
        self.error_message = error_message
        self.error_traceback = traceback
        self.save(update_fields=[
            'status', 'completed_at', 'error_message', 'error_traceback', 'updated_at'
        ])

    def skip(self, reason: str = ''):
        """Mark as skipped."""
        self.status = 'skipped'
        self.completed_at = timezone.now()
        self.error_message = reason
        self.save(update_fields=['status', 'completed_at', 'error_message', 'updated_at'])

    @property
    def duration_seconds(self):
        """Get execution duration in seconds."""
        if not self.started_at:
            return None
        end = self.completed_at or timezone.now()
        return (end - self.started_at).total_seconds()

    def update_stats(self, tokens: int = 0, cost: float = 0, llm_calls: int = 0):
        """Update token/cost statistics."""
        self.tokens_used += tokens
        self.cost_usd += cost
        self.llm_calls += llm_calls
        self.save(update_fields=['tokens_used', 'cost_usd', 'llm_calls', 'updated_at'])


class AgentSelectionDecision(TenantModelMixin):
    """Records AA system's agent selection decision.

    Tracks which agents were selected for an execution round and why.
    Corresponds to AgentScope's SelectionDecision and CandidateRanking.
    """

    DECISION_SOURCE_CHOICES = [
        ('system', 'System'),
        ('user', 'User'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution_round = models.ForeignKey(
        ExecutionRound,
        on_delete=models.CASCADE,
        related_name='agent_selections',
    )
    agent = models.ForeignKey(
        'api.Agent',
        on_delete=models.SET_NULL,
        null=True,
        related_name='selection_decisions',
    )
    agent_name = models.CharField(max_length=100, blank=True, help_text='Cached agent name')

    # Scoring details
    s_base_score = models.FloatField(default=0, help_text='Base capability score')
    requirement_fit_score = models.FloatField(default=0, help_text='Requirement fit score')
    total_score = models.FloatField(default=0, help_text='Combined total score')

    # Detailed scoring breakdown (matches AgentScope CandidateRanking)
    scoring_breakdown = models.JSONField(default=dict, help_text='Detailed scoring breakdown')

    # Requirement fit details (from RequirementFitBreakdown)
    requirement_fit_matched = models.JSONField(
        default=dict,
        help_text='Matched capabilities by field {field: [values]}'
    )
    requirement_fit_missing = models.JSONField(
        default=dict,
        help_text='Missing capabilities by field {field: [values]}'
    )
    requirement_fit_partial = models.JSONField(
        default=dict,
        help_text='Partial match scores by field {field: score}'
    )
    requirement_fit_rationales = models.JSONField(
        default=list,
        help_text='Explanation rationales for requirement fit'
    )

    # Cold start handling
    is_cold_start = models.BooleanField(default=False, help_text='Whether agent was in cold start')
    cold_start_slot_reserved = models.BooleanField(
        default=False,
        help_text='Whether cold start bonus was applied'
    )

    # Risk notes
    risk_notes = models.JSONField(default=list, help_text='Risk notes for this candidate')

    # Selection outcome
    is_selected = models.BooleanField(default=False, help_text='Whether this agent was actually selected')
    decision_source = models.CharField(
        max_length=10,
        choices=DECISION_SOURCE_CHOICES,
        default='system',
        help_text='How the selection was made'
    )

    # Legacy fields for compatibility
    reasons = models.TextField(blank=True, help_text='Selection reasons (legacy)')
    role_assigned = models.CharField(max_length=100, blank=True, help_text='Role assigned to agent')

    # Order in ranking
    selection_order = models.IntegerField(default=0, help_text='Rank order (0 = best)')
    batch_index = models.IntegerField(default=0, help_text='Selection batch index')

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['selection_order']
        indexes = [
            models.Index(fields=['execution_round', 'selection_order']),
            models.Index(fields=['execution_round', 'is_selected']),
            models.Index(fields=['agent', 'created_at']),
        ]

    def __str__(self):
        agent_display = self.agent_name or (self.agent.name if self.agent else 'Unknown')
        selected = '✓' if self.is_selected else ''
        return f"{selected}{agent_display} for {self.execution_round} (score: {self.total_score:.2f})"

    def save(self, *args, **kwargs):
        # Cache agent name
        if self.agent and not self.agent_name:
            self.agent_name = self.agent.name
        super().save(*args, **kwargs)


class ExecutionArtifact(TenantModelMixin):
    """Generated artifacts (code, config, documents) from execution."""

    ARTIFACT_TYPE_CHOICES = [
        ('code', 'Code'),
        ('config', 'Config'),
        ('document', 'Document'),
        ('test', 'Test'),
        ('style', 'Style'),
        ('asset', 'Asset'),
        ('other', 'Other'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution_round = models.ForeignKey(
        ExecutionRound,
        on_delete=models.CASCADE,
        related_name='artifacts',
    )

    # Optional: link to specific requirement execution
    requirement_execution = models.ForeignKey(
        RequirementExecution,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='artifacts',
        help_text='The requirement execution that generated this artifact'
    )

    # File info
    artifact_type = models.CharField(max_length=20, choices=ARTIFACT_TYPE_CHOICES, default='code')
    file_path = models.CharField(max_length=500, help_text='Relative path in workspace')
    file_name = models.CharField(max_length=255)
    language = models.CharField(max_length=50, blank=True, help_text='Programming language if code')

    # Content (for small files, store directly; large files use S3)
    content = models.TextField(blank=True)
    content_hash = models.CharField(max_length=64, blank=True, help_text='SHA256 hash of content')
    size_bytes = models.IntegerField(default=0)

    # S3 storage for large files
    s3_key = models.CharField(max_length=500, blank=True, help_text='S3 key if stored externally')

    # Generation info
    generated_by_agent = models.ForeignKey(
        'api.Agent',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='generated_artifacts',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Change metadata (git diff pipeline)
    CHANGE_TYPE_CHOICES = [
        ('', 'Unknown'),
        ('added', 'Added'),
        ('modified', 'Modified'),
        ('deleted', 'Deleted'),
    ]
    change_type = models.CharField(
        max_length=20, choices=CHANGE_TYPE_CHOICES, default='', blank=True,
        help_text='Git change type: added/modified/deleted, empty = unknown',
    )
    additions = models.IntegerField(default=0, help_text='Lines added (git diff)')
    deletions = models.IntegerField(default=0, help_text='Lines deleted (git diff)')
    author_agent_name = models.CharField(
        max_length=100, blank=True, default='', help_text='Name of the agent that authored this change',
    )

    class Meta:
        ordering = ['file_path']
        indexes = [
            models.Index(fields=['execution_round', 'artifact_type']),
            models.Index(fields=['file_path']),
        ]

    def __str__(self):
        return f"{self.file_path} ({self.artifact_type})"


class ExecutionLog(TenantModelMixin):
    """Detailed execution logs for debugging and analysis."""

    LEVEL_CHOICES = [
        ('debug', 'Debug'),
        ('info', 'Info'),
        ('warning', 'Warning'),
        ('error', 'Error'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution_round = models.ForeignKey(
        ExecutionRound,
        on_delete=models.CASCADE,
        related_name='logs',
    )

    # Optional: link to specific requirement execution
    requirement_execution = models.ForeignKey(
        RequirementExecution,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='logs',
        help_text='The requirement execution this log belongs to'
    )

    # Log details
    level = models.CharField(max_length=10, choices=LEVEL_CHOICES, default='info')
    message = models.TextField()
    metadata = models.JSONField(default=dict)

    # Source
    agent = models.ForeignKey(
        'api.Agent',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='execution_logs',
    )
    source = models.CharField(max_length=100, blank=True, help_text='Log source (e.g., module name)')

    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['timestamp']
        indexes = [
            models.Index(fields=['execution_round', 'level']),
            models.Index(fields=['timestamp']),
        ]

    def __str__(self):
        return f"[{self.level.upper()}] {self.message[:50]}..."


class ExecutionProgress(models.Model):
    """Real-time progress tracking for SSE updates.

    This is a lightweight model for tracking current progress state.
    """

    execution_round = models.OneToOneField(
        ExecutionRound,
        on_delete=models.CASCADE,
        related_name='progress',
        primary_key=True,
    )

    # Current state
    current_phase = models.CharField(max_length=50, default='initializing')
    current_agent = models.CharField(max_length=100, blank=True)
    current_task = models.CharField(max_length=255, blank=True)

    # Progress percentage (0-100)
    progress_percent = models.IntegerField(default=0)

    # Counts
    completed_tasks = models.IntegerField(default=0)
    total_tasks = models.IntegerField(default=0)
    completed_requirements = models.IntegerField(default=0)
    total_requirements = models.IntegerField(default=0)

    # Current requirement being processed (for task sharding)
    current_requirement_id = models.CharField(max_length=50, blank=True)
    current_inner_round = models.IntegerField(default=0)

    # Topology state for monitoring flow diagram
    topology_state = models.JSONField(
        default=dict, blank=True,
        help_text='拓扑节点状态: {nodes: {node_id: {status, started_at, completed_at}}, ...}',
    )

    # Last update
    last_event = models.CharField(max_length=50, blank=True)
    last_event_data = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Progress for {self.execution_round}: {self.progress_percent}%"

    def update_phase(self, phase, agent='', task=''):
        """Update current execution phase."""
        self.current_phase = phase
        self.current_agent = agent
        self.current_task = task
        self.save(update_fields=['current_phase', 'current_agent', 'current_task', 'updated_at'])

    def update_progress(self, percent, completed_tasks=None, total_tasks=None):
        """Update progress percentage."""
        self.progress_percent = min(100, max(0, percent))
        if completed_tasks is not None:
            self.completed_tasks = completed_tasks
        if total_tasks is not None:
            self.total_tasks = total_tasks
        self.save(update_fields=['progress_percent', 'completed_tasks', 'total_tasks', 'updated_at'])

    def set_event(self, event_type, event_data=None):
        """Record last event for SSE broadcast."""
        self.last_event = event_type
        self.last_event_data = event_data or {}
        self.save(update_fields=['last_event', 'last_event_data', 'updated_at'])

    def update_requirement(self, requirement_id: str, inner_round: int):
        """Update current requirement being processed."""
        self.current_requirement_id = requirement_id
        self.current_inner_round = inner_round
        self.save(update_fields=['current_requirement_id', 'current_inner_round', 'updated_at'])


class ExecutionCheckpoint(TenantModelMixin):
    """Agent execution checkpoint for suspend-resume capability.

    Stores Agent state snapshots when suspending execution before a tool call,
    enabling the Worker to be released and later resumed with tool results.

    Part of the Per-Tool-Call task sharding architecture.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution_round = models.ForeignKey(
        ExecutionRound,
        on_delete=models.CASCADE,
        related_name='checkpoints',
    )

    # Agent identification
    agent_id = models.CharField(max_length=100, help_text='Agent identifier in registry')
    node_id = models.CharField(max_length=50, help_text='Node ID in TaskGraph')

    # Agent state snapshot (from agent.state_dict())
    agent_state = models.JSONField(help_text='Serialized Agent state')

    # Tool call information
    pending_tool_calls = models.JSONField(
        default=list,
        help_text='List of pending ToolUseBlock dicts'
    )
    tool_results = models.JSONField(
        default=dict,
        help_text='Map of tool_call_id -> result'
    )

    # Loop state tracking
    current_iteration = models.IntegerField(default=0, help_text='Current ReAct iteration')

    # LLM conversation history for stepped execution
    llm_messages = models.JSONField(
        default=list,
        help_text='LLM message history for SteppedReActExecutor resume'
    )

    # Round coordination
    inner_round_number = models.IntegerField(default=1, help_text='Inner round within project execution')

    # Status
    STATUS_CHOICES = [
        ('suspended', 'Suspended'),  # Waiting for tool results
        ('resuming', 'Resuming'),    # Being resumed
        ('completed', 'Completed'),  # Agent finished
        ('failed', 'Failed'),        # Callback lost or timed out
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='suspended')

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['execution_round', 'agent_id']),
            models.Index(fields=['execution_round', 'status']),
        ]

    def __str__(self):
        return f"Checkpoint {self.agent_id} @ iter {self.current_iteration} ({self.status})"

    def add_tool_result(self, tool_call_id: str, result: dict):
        """Add a tool result to the checkpoint."""
        self.tool_results[tool_call_id] = result
        self.save(update_fields=['tool_results', 'updated_at'])

    def add_tool_error(self, tool_call_id: str, error: str):
        """Add a tool error to the checkpoint."""
        self.tool_results[tool_call_id] = {
            'error': True,
            'message': error,
        }
        self.save(update_fields=['tool_results', 'updated_at'])

    def all_tools_completed(self) -> bool:
        """Check if all pending tool calls have results."""
        return len(self.tool_results) >= len(self.pending_tool_calls)

    def try_mark_resuming(self) -> bool:
        """Atomically transition from suspended to resuming.

        Returns:
            `bool`: True if this call performed the transition (caller
            should trigger the next reasoning task).  False if the
            checkpoint was already picked up by another worker.
        """
        from django.db import transaction

        with transaction.atomic():
            locked = (
                ExecutionCheckpoint.objects
                .select_for_update()
                .filter(id=self.id, status='suspended')
                .update(status='resuming')
            )
        if locked:
            self.status = 'resuming'
        return locked > 0

    def mark_resuming(self):
        """Mark checkpoint as being resumed."""
        self.status = 'resuming'
        self.save(update_fields=['status', 'updated_at'])

    def mark_completed(self):
        """Mark checkpoint as completed (Agent finished)."""
        self.status = 'completed'
        self.save(update_fields=['status', 'updated_at'])


class PreviewSession(TenantModelMixin):
    """Preview session for running code previews.

    A preview session is created when an execution round generates code
    that needs to be previewed (e.g., frontend/backend applications).
    The session reuses the existing ECS container from execution.

    Architecture: Direct ECS public IP access (no ALB).
    URL format: http://{public_ip}:{port}/

    Attributes:
        execution_round: The execution round this preview belongs to
        status: Current preview status
            (pending/building/running/stopping/stopped/error)
        preview_type: Type of preview (static/frontend/backend/fullstack)
        preview_config: AI-generated configuration for the preview
        container_ip: Public IP of the ECS container
        exposed_port: Port the preview service is running on
        preview_hash: Unique hash for identification
        expires_at: When the preview session expires (24 hours by default)
    """

    PREVIEW_STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('building', 'Building'),
        ('running', 'Running'),
        ('stopping', 'Stopping'),
        ('stopped', 'Stopped'),
        ('error', 'Error'),
    ]

    PREVIEW_TYPE_CHOICES = [
        ('static', 'Static'),
        ('frontend', 'Frontend'),
        ('backend', 'Backend'),
        ('fullstack', 'Fullstack'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    execution_round = models.OneToOneField(
        ExecutionRound,
        on_delete=models.CASCADE,
        related_name='preview_session',
        help_text='The execution round this preview belongs to (one-to-one)',
    )

    # Status
    status = models.CharField(
        max_length=20,
        choices=PREVIEW_STATUS_CHOICES,
        default='pending',
    )
    status_message = models.TextField(blank=True)

    # Preview configuration (AI-generated)
    preview_config = models.JSONField(
        default=dict,
        help_text='AI-generated config: install_command, build_command, start_command, port, healthcheck_path',
    )
    preview_type = models.CharField(
        max_length=20,
        choices=PREVIEW_TYPE_CHOICES,
        default='frontend',
    )

    # Container info (reuses ECS from execution_round.ecs_context)
    container_ip = models.GenericIPAddressField(null=True, blank=True)
    exposed_port = models.IntegerField(default=3000)

    # Dual-port routing (set by orchestrator after service verification)
    # Frontend port serves static pages; backend port serves /api/*.
    # These are used by the ECS-side Caddy reverse proxy to route
    # requests under https://p{round_prefix}.ones.yisuitec.com/.
    frontend_port = models.IntegerField(null=True, blank=True)
    backend_port = models.IntegerField(null=True, blank=True)

    # Short execution_round id prefix (first 8 hex chars) used as the
    # subdomain slug in the preview URL.  Populated in save().
    round_prefix = models.CharField(
        max_length=8, db_index=True, blank=True, default="",
    )

    # Access info
    preview_hash = models.CharField(max_length=12, unique=True, db_index=True)

    # NOTE: preview_url is now a computed property, not a model field
    # Legacy field kept for migration compatibility
    _preview_url_legacy = models.URLField(blank=True)

    # Timing
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    last_accessed_at = models.DateTimeField(null=True, blank=True)

    # Logs
    build_logs = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', 'expires_at']),
            models.Index(fields=['preview_hash']),
        ]

    def __str__(self):
        return f"Preview {self.preview_hash} ({self.status})"

    def save(self, *args, **kwargs):
        from datetime import timedelta

        # Generate preview_hash if not set
        if not self.preview_hash:
            self.preview_hash = uuid.uuid4().hex[:12]

        # Set expires_at if not set (24 hours from now)
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(hours=24)

        # Derive round_prefix from execution_round.id if not set
        if not self.round_prefix and self.execution_round_id:
            self.round_prefix = str(self.execution_round_id).replace(
                "-", "",
            )[:8]

        super().save(*args, **kwargs)

    @property
    def preview_url(self) -> str:
        """Generate preview URL served via the configured wildcard domain.

        Returns the wildcard subdomain URL.  The ECS-side Caddy reverse
        proxies requests to this subdomain based on the container_ip /
        frontend_port / backend_port stored here. The base domain comes
        from ``settings.PREVIEW_DOMAIN`` so staging and production can
        each serve their own previews.

        Returns:
            Wildcard subdomain URL, or empty string if not ready.
        """
        if (
            self.status == "running"
            and self.round_prefix
            and not self.is_expired
        ):
            from django.conf import settings
            domain = getattr(settings, "PREVIEW_DOMAIN", "ones.yisuitec.com")
            return f"https://p{self.round_prefix}.{domain}/"
        return ""

    @property
    def direct_preview_url(self) -> str:
        """Legacy direct URL using container_ip:port.

        Only usable from within the VPC.  Kept for debugging.
        """
        if self.container_ip and self.exposed_port:
            return f"http://{self.container_ip}:{self.exposed_port}/"
        return ""

    @property
    def service_entries(self) -> list[dict]:
        """Serialize child PreviewServices to a front-end-friendly list.

        Returns a list of ``{slug, label, type, url, credentials}``
        dicts — one per declared service — for UI rendering.
        """
        out = []
        for svc in self.services.all().order_by(
            "-is_primary", "service_type", "slug",
        ):
            out.append(svc.to_dict())
        return out

    @property
    def ecs_task_arn(self) -> str | None:
        """Get ECS task ARN from associated execution round."""
        if self.execution_round and self.execution_round.ecs_context:
            return self.execution_round.ecs_context.get('task_arn')
        return None

    @property
    def is_expired(self) -> bool:
        """Check if preview session has expired."""
        return timezone.now() >= self.expires_at

    def extend_expiry(self, hours: int = 24):
        """Extend preview expiry time.

        Args:
            hours: Number of hours to extend (default 24)
        """
        from datetime import timedelta
        now = timezone.now()
        base = max(now, self.expires_at)
        self.expires_at = base + timedelta(hours=hours)
        self.save(update_fields=['expires_at'])

    def mark_building(self):
        """Mark preview as building."""
        self.status = 'building'
        self.started_at = timezone.now()
        self.save(update_fields=['status', 'started_at'])

    def mark_running(self, container_ip: str, port: int):
        """Mark preview as running.

        Args:
            container_ip: Public IP of the container
            port: Port the service is running on
        """
        self.status = 'running'
        self.container_ip = container_ip
        self.exposed_port = port
        self.save(update_fields=['status', 'container_ip', 'exposed_port'])

    def mark_stopped(self):
        """Mark preview as stopped."""
        self.status = 'stopped'
        self.save(update_fields=['status'])

    def mark_error(self, message: str):
        """Mark preview as error.

        Args:
            message: Error message
        """
        self.status = 'error'
        self.status_message = message
        self.save(update_fields=['status', 'status_message'])

    def append_log(self, log_line: str):
        """Append a line to build logs.

        Args:
            log_line: Log line to append
        """
        self.build_logs += f"{log_line}\n"
        self.save(update_fields=['build_logs'])


class PreviewService(models.Model):
    """A single service inside a PreviewSession.

    Replaces the old single ``frontend_port`` / ``backend_port``
    fields with an N:1 relation so a project can expose multiple
    frontends (user / admin / merchant) and backends.

    Agents declare each service in ``startup_manifest.json``::

        {
          "services": [
            {
              "name": "user-app",
              "type": "frontend",
              "slug": "user",
              "label": "用户端",
              "port": 3000,
              "is_primary": true,
              "credentials": [
                {"role": "测试账号", "username": "u1", "password": "123"}
              ]
            },
            {
              "name": "admin-dashboard",
              "type": "frontend",
              "slug": "admin",
              "label": "管理后台",
              "port": 3001,
              "credentials": [
                {"role": "管理员", "username": "admin",
                 "password": "admin123", "login_url": "/admin/login"}
              ]
            },
            {
              "name": "main-api",
              "type": "backend",
              "slug": "api",
              "port": 8000
            }
          ]
        }

    The ECS-side Caddy uses ``slug`` to generate per-service
    subdomains: ``{slug}-p{round_prefix}.ones.yisuitec.com``.
    The ``is_primary`` frontend is additionally served at the bare
    ``p{round_prefix}.ones.yisuitec.com``.
    """

    SERVICE_TYPE_CHOICES = [
        ("frontend", "Frontend"),
        ("backend", "Backend"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        PreviewSession,
        on_delete=models.CASCADE,
        related_name="services",
    )
    name = models.CharField(
        max_length=100,
        help_text="Agent-declared service name (e.g. 'user-app')",
    )
    service_type = models.CharField(
        max_length=20,
        choices=SERVICE_TYPE_CHOICES,
    )
    slug = models.CharField(
        max_length=32,
        help_text="URL slug; forms {slug}-p{round}.ones.yisuitec.com",
    )
    label = models.CharField(
        max_length=100,
        blank=True,
        help_text="Human-readable label shown in the Delivery UI",
    )
    port = models.IntegerField()
    is_primary = models.BooleanField(
        default=False,
        help_text="If true, this frontend is served at the bare subdomain",
    )
    metadata = models.JSONField(
        default=dict, blank=True,
        help_text="Free-form metadata: credentials, entry paths, description",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["session", "service_type"]),
            models.Index(fields=["session", "slug"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "slug"],
                name="unique_slug_per_session",
            ),
        ]
        ordering = ["-is_primary", "service_type", "slug"]

    def __str__(self) -> str:
        return (
            f"{self.slug}/{self.service_type}:{self.port} "
            f"@ session={self.session_id}"
        )

    @property
    def url(self) -> str:
        """Public URL for this service via ``settings.PREVIEW_DOMAIN``."""
        prefix = self.session.round_prefix
        if not prefix:
            return ""
        from django.conf import settings
        domain = getattr(settings, "PREVIEW_DOMAIN", "ones.yisuitec.com")
        # Primary frontend → bare subdomain
        if self.is_primary and self.service_type == "frontend":
            return f"https://p{prefix}.{domain}/"
        return f"https://{self.slug}-p{prefix}.{domain}/"

    def to_dict(self) -> dict:
        """Serialize for the frontend Delivery page."""
        creds = self.metadata.get("credentials") or []
        if isinstance(creds, dict):
            creds = [creds]
        return {
            "name": self.name,
            "type": self.service_type,
            "slug": self.slug,
            "label": self.label or self.slug,
            "port": self.port,
            "is_primary": self.is_primary,
            "url": self.url,
            "credentials": creds,
            "description": self.metadata.get("description", ""),
        }


class BundleRelease(models.Model):
    """A named orchestrator code bundle registered for deploy.

    Replaces the CODE_BUNDLE_URL env-file approach. Bundles are registered
    here by ops/CI; Celery tasks read the URL at round-launch time via
    ``orchestration.bundle_resolver.resolve_bundle_url``. This decouples
    bundle-version switching from systemd restarts (which previously
    killed in-flight ``execute_project_a2a`` tasks — see
    ``bundle_fire_and_forget_deploy.md`` memory).

    Tiers:
      * ``production`` — the default bundle used by rounds without an
        explicit pin.  At most one per tier may have ``is_current=True``.
      * ``beta`` — fire-and-forget test bundles. Multiple betas may
        coexist; pin a round via ``ExecutionRound.bundle_version``.
      * ``experimental`` — for one-off / canary bundles, not meant to
        stay around.
      * ``retired`` — historical, kept for audit.
    """

    class Tier(models.TextChoices):
        PRODUCTION = 'production', 'Production'
        BETA = 'beta', 'Beta'
        EXPERIMENTAL = 'experimental', 'Experimental'
        RETIRED = 'retired', 'Retired'

    version = models.CharField(
        max_length=64, unique=True,
        help_text='Bundle version identifier, e.g. "v119.3" or "v119.3-beta"',
    )
    url = models.URLField(
        max_length=512,
        help_text='OSS (or S3) URL to the bundle tarball',
    )
    tier = models.CharField(
        max_length=16, choices=Tier.choices, default=Tier.BETA,
    )
    is_current = models.BooleanField(
        default=False,
        help_text='Marks the default bundle within its tier. '
                  'Only one row per tier may have is_current=True.',
    )
    description = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['tier', 'is_current'],
                name='execution_b_tier_f_current_idx',
            ),
        ]
        constraints = [
            # At most one is_current=True per tier. Using UniqueConstraint
            # with a condition lets multiple is_current=False rows coexist.
            models.UniqueConstraint(
                fields=['tier'],
                condition=models.Q(is_current=True),
                name='bundle_one_current_per_tier',
            ),
        ]

    def __str__(self):
        marker = ' *' if self.is_current else ''
        return f'{self.version} [{self.tier}]{marker}'

    def promote(self, to_tier: str = Tier.PRODUCTION) -> None:
        """Atomically mark this bundle as current within ``to_tier``.

        Any existing is_current row in the target tier is demoted to
        is_current=False (retains its tier).  This bundle is moved to
        ``to_tier`` and marked current.
        """
        from django.db import transaction
        with transaction.atomic():
            (
                BundleRelease.objects
                .select_for_update()
                .filter(tier=to_tier, is_current=True)
                .exclude(pk=self.pk)
                .update(is_current=False)
            )
            self.tier = to_tier
            self.is_current = True
            self.save(update_fields=['tier', 'is_current', 'updated_at'])


class SkillRelease(models.Model):
    """A versioned skill bundle in the OSS registry (P-G.2).

    Mirrors :class:`BundleRelease` for the orchestrator code bundle, but
    targets a different artefact class:

    * A *bundle* is the orchestrator's Python code (one per round).
    * A *skill* is a self-contained Claude Skill directory (SKILL.md +
      optional ``references/`` / ``scripts/`` / ``templates/``) that
      Claude Code CLI auto-loads from ``/home/node/.claude/skills/``.

    Skills are generated by the Skills Creator pipeline (P-G.2 Task 3)
    from user-uploaded materials, packaged into a tar.gz, uploaded to
    OSS, and registered here.  Round-time agents fetch the bundle on
    demand via :func:`orchestration.composer.skill_registry.fetch_skill_bundle`.

    Tier model is intentionally identical to ``BundleRelease`` so the
    staging/production gating story is the same: ``beta`` for in-flight
    test skills, ``production`` for vetted skills the platform installs
    by default.  ``is_current`` is unique *per (name, tier)* — a skill
    name can have one current beta + one current production
    independently.
    """

    class Tier(models.TextChoices):
        PRODUCTION = 'production', 'Production'
        BETA = 'beta', 'Beta'
        EXPERIMENTAL = 'experimental', 'Experimental'
        RETIRED = 'retired', 'Retired'

    class HivecoreType(models.TextChoices):
        """7 + 1 skill categories (see ``orchestration.composer.skill_registry``)."""
        PERSONA = 'persona', 'Persona'
        PERSONA_MODIFIER = 'persona_modifier', 'Persona Modifier'
        KNOWLEDGE = 'knowledge', 'Knowledge'
        WORKFLOW = 'workflow', 'Workflow'
        TOOLS = 'tools', 'Tools'
        GATES = 'gates', 'Gates'
        MEMORY = 'memory', 'Memory'
        COLLABORATION = 'collaboration', 'Collaboration'

    class HivecoreTier(models.TextChoices):
        """Body permission ceiling (5-tier, see ``orchestration.composer.models``)."""
        SANDBOXED = 'sandboxed', 'Sandboxed'
        READER = 'reader', 'Reader'
        COMMUNICATOR = 'communicator', 'Communicator'
        WORKSHOP = 'workshop', 'Workshop'
        ADMIN = 'admin', 'Admin'

    name = models.CharField(
        max_length=128, db_index=True,
        help_text='Skill name (kebab-case), e.g. "fastapi-async" or "tailwind-tokens".',
    )
    version = models.CharField(
        max_length=64,
        help_text='Skill version identifier, e.g. "2026-05-12-001" or "v1.2.0".',
    )
    oss_key = models.CharField(
        max_length=256,
        help_text='OSS object key under the skills bucket prefix '
                  '(e.g. "skills/fastapi-async/2026-05-12-001.tar.gz").',
    )
    sha256 = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text='Hex sha256 of the tarball bytes uploaded to OSS. '
                  'Used by fetch_skill_bundle to verify integrity. '
                  'Blank for rows predating migration 0020.',
    )
    tier = models.CharField(
        max_length=16, choices=Tier.choices, default=Tier.BETA,
    )
    is_current = models.BooleanField(
        default=False,
        help_text='Marks the default version within (name, tier). '
                  'Only one row per (name, tier) may have is_current=True.',
    )
    hivecore_type = models.CharField(
        max_length=20, choices=HivecoreType.choices,
        help_text='Which of the 8 HiveCore skill categories this fits.',
    )
    hivecore_tier = models.CharField(
        max_length=20, choices=HivecoreTier.choices,
        default=HivecoreTier.WORKSHOP,
        help_text='Required body permission ceiling. Composer uses this '
                  'to compute the agent\'s effective tier (max over all '
                  'installed skills).',
    )
    for_templates = models.JSONField(
        default=list,
        help_text='List of shell template ids this skill targets, '
                  'e.g. ["code-frontend", "code-backend"]. Empty = universal.',
    )
    description = models.TextField(blank=True, default='')
    created_by_tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='authored_skills',
        help_text='Tenant who authored this skill via Skill Wizard. '
                  'NULL = platform-provided.',
    )
    author_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='authored_skill_releases',
        help_text='User who authored this skill (royalty recipient). '
                  'NULL = platform-provided skill (no royalty).',
    )
    royalty_percent = models.DecimalField(
        max_digits=5, decimal_places=2,
        default=Decimal('0'),
        help_text='Author royalty percentage on each install or per-use '
                  'charge. 0..100. Combined with billing engine - billing '
                  'logic itself is out of P-G.4 scope.',
    )
    est_cost_cny = models.DecimalField(
        max_digits=10, decimal_places=4,
        null=True, blank=True,
        help_text='Estimated cost in CNY for one install/use. NULL = '
                  'undisclosed (frontend renders "成本待定"). The actual '
                  'cost model (per-install vs per-use) is deferred '
                  'beyond P-G.4 MVP.',
    )
    description_short = models.CharField(
        max_length=500, blank=True, default='',
        help_text='<=500-char summary shown in the proposal UI and '
                  'included in Claude Code init payload. Use this '
                  'instead of `description` for UI-facing text - keeps '
                  'sidecar init token cost bounded.',
    )
    is_public = models.BooleanField(
        default=False,
        db_index=True,
        help_text='True = in public pool (cross-tenant visible + participates in dedup), '
                  'False = private (only author tenant visible, skips dedup). '
                  'Container LLM auto-create defaults True; Creator Platform upload defaults False.',
    )
    quality_score = models.FloatField(
        null=True, blank=True,
        help_text='LLM-as-judge overall score (0-1). NULL = not evaluated yet. '
                  'Threshold for experimental → beta promote is 0.6 (Phase B D9).',
    )
    evaluated_at = models.DateTimeField(null=True, blank=True)
    evaluation_failure = models.TextField(
        blank=True, default='',
        help_text='LLM-judge rejection reason. Empty string = not evaluated or passed.',
    )
    test_run_summary = models.JSONField(
        null=True, blank=True,
        help_text='Aggregated test report from run_multi_scenario_test: '
                  '{pass_rate, per_scenario: [...], failure_modes: [...]}. '
                  'Mirrors the same blob written into '
                  'SkillCreatorSession.test_run_summary on the wizard path.',
    )
    preview_md = models.TextField(
        blank=True, default='',
        help_text='Markdown preview shown to catalog UI and R4 LLM: '
                  'example invocations, expected outputs, "when to use" '
                  'hints. Generated by SkillsCreator preview step.',
    )
    # P-G.5 Stage 3 — official skill-creator pipeline outputs
    preview_html_url = models.TextField(
        blank=True, default='',
        help_text='Signed OSS URL to the eval-viewer HTML; '
                  'refreshed on read via serializer when '
                  'preview_signed_until < now.',
    )
    preview_oss_key = models.CharField(
        max_length=512, blank=True, default='',
        help_text='OSS key under hive-preview-cache bucket for the '
                  'eval-viewer HTML. Used to re-sign URL on demand.',
    )
    preview_signed_until = models.DateTimeField(
        null=True, blank=True,
        help_text='When the current preview_html_url signature expires.',
    )
    benchmark = models.JSONField(
        default=dict, blank=True,
        help_text='benchmark.json content from skill-creator: '
                  'pass_rate, per-eval metrics, time/tokens.',
    )
    scenarios_dump = models.JSONField(
        null=True, blank=True,
        help_text='Snapshot of the auto-generated scenarios used to '
                  'evaluate this release. Lets the catalog show "what '
                  'we tested" without joining SkillTestScenario.',
    )
    price_credits = models.IntegerField(
        default=0,
        help_text='Per-invocation sale price in tenant credits, set by '
                  'the creator at publish time. Separate from est_cost_cny '
                  '(platform cost estimate). 0 means free.',
    )
    tags = models.JSONField(
        default=list, blank=True,
        help_text='Up to 8 user-assigned tags (≤32 chars each). Length '
                  'validated by publish serializer, not at DB level.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        unique_together = [('name', 'version')]
        indexes = [
            models.Index(
                fields=['name', 'tier', 'is_current'],
                name='skill_n_t_c_idx',
            ),
            models.Index(fields=['hivecore_type'], name='skill_hctype_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['name', 'tier'],
                condition=models.Q(is_current=True),
                name='skill_one_current_per_name_tier',
            ),
        ]

    def __str__(self):
        marker = ' *' if self.is_current else ''
        return f'{self.name}@{self.version} [{self.tier}]{marker}'

    @property
    def is_platform(self) -> bool:
        """True iff this skill is platform-provided (no author, no tenant).

        Platform skills auto-install without user approval (P-G.4 P3).
        Single source of truth for the predicate — used by the catalog
        serializer and the proposal builder.
        """
        return (
            self.author_user_id is None
            and self.created_by_tenant_id is None
        )

    def promote(self, to_tier: str = Tier.PRODUCTION) -> None:
        """Atomically mark this skill as current within ``(name, to_tier)``.

        Demotes any existing is_current row for the same name within
        the target tier.  Other skill names are untouched.
        """
        from django.db import transaction
        with transaction.atomic():
            (
                SkillRelease.objects
                .select_for_update()
                .filter(name=self.name, tier=to_tier, is_current=True)
                .exclude(pk=self.pk)
                .update(is_current=False)
            )
            self.tier = to_tier
            self.is_current = True
            self.save(update_fields=['tier', 'is_current', 'updated_at'])


class SkillProposal(models.Model):
    """A skill-install proposal awaiting user decision (P-G.4).

    One row per orchestrator-submitted proposal within an ExecutionRound.
    ``round_seq`` distinguishes the initial-round proposal (0) from
    fix-round-N proposals (1, 2, ...). History is preserved (P5 — design
    doc 2026-05-14).

    Decision is captured in ``final_skills`` (the canonical authoritative
    list — P7 decision):
      * NULL → still pending
      * [] (empty list) → user rejected; round soft-fails with baked baseline
      * non-empty → user approved (possibly with edits); install this list

    The ``status`` enum is derived from ``final_skills`` + ``decided_at``
    on every ``decide()`` call. Do not write status directly.
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending user decision'
        APPROVED = 'approved', 'User approved'
        REJECTED = 'rejected', 'User rejected'
        AUTO_REJECTED = 'auto_rejected', 'Auto-rejected (24h timeout)'
        AUTO_APPROVED = 'auto_approved', 'Auto-approved (all platform skills)'

    round = models.ForeignKey(
        'execution.ExecutionRound',
        on_delete=models.CASCADE,
        related_name='skill_proposals',
    )
    round_seq = models.PositiveSmallIntegerField(
        default=0,
        help_text='0 = initial-round proposal; 1, 2, ... = fix-round-N. '
                  'Unique within (round, round_seq).',
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING,
        db_index=True,
    )
    proposed_skills = models.JSONField(
        default=list,
        help_text='List of {name, est_cost_cny, requested_by_agents[]} '
                  'submitted by orchestrator (platform skills excluded - '
                  'those are auto-installed without proposal).',
    )
    final_skills = models.JSONField(
        null=True, blank=True,
        help_text='Authoritative list of skill names the user wishes to '
                  'install. NULL = pending. [] = rejected. Non-empty = '
                  'approved (may differ from proposed_skills if user '
                  'edited).',
    )
    auto_created_skills = models.JSONField(
        default=list, blank=True,
        help_text='Read-only metadata for skills that the orchestrator '
                  'auto-created via skillscreator during this round (P-G.5). '
                  'List of {name, requested_by_agent, reason?}. '
                  'User cannot reject these (they are already created); '
                  'this field exists so the UI can show them.',
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='decided_skill_proposals',
    )

    class Meta:
        ordering = ['round_id', 'round_seq']
        unique_together = [('round', 'round_seq')]
        indexes = [
            models.Index(
                fields=['round', 'status'], name='sp_round_status_idx',
            ),
        ]

    def __str__(self):
        return (
            f'SkillProposal(round={self.round_id}, '
            f'seq={self.round_seq}, status={self.status})'
        )

    def decide(self, final_skills, decided_by=None, auto=False):
        """Apply a user decision (or auto-decision).

        Args:
            final_skills (`list[str] | None`):
                Final authoritative skill-name list. Empty list means
                reject. ``None`` is invalid here (use directly on the
                ORM if you really need to clear).
            decided_by (`User | None`):
                The user who decided. NULL when ``auto=True``.
            auto (`bool`):
                Whether this is an auto-decision (timeout or platform-only
                auto-approve). Picks the appropriate AUTO_* status.
        """
        if final_skills is None:
            raise ValueError('final_skills must be a list, not None')
        self.final_skills = list(final_skills)
        self.decided_at = timezone.now()
        self.decided_by = decided_by
        if not final_skills:
            self.status = (
                self.Status.AUTO_REJECTED if auto else self.Status.REJECTED
            )
        else:
            self.status = (
                self.Status.AUTO_APPROVED if auto else self.Status.APPROVED
            )
        self.save(update_fields=[
            'final_skills', 'decided_at', 'decided_by', 'status',
        ])


class ProjectSkillGrant(models.Model):
    """Per-project ledger of approved skills (P-G.4 P6 — same-project reuse).

    Once a user approves a skill in any ExecutionRound under a Project, the
    skill is automatically pre-approved for subsequent ExecutionRounds in
    the same Project. New Projects do NOT inherit grants.

    Granted by skill *name* (not version) — re-publishing a skill under
    the same name keeps the grant.
    """

    project = models.ForeignKey(
        'api.Project',
        on_delete=models.CASCADE,
        related_name='skill_grants',
    )
    skill_name = models.CharField(max_length=128, db_index=True)
    granted_at = models.DateTimeField(auto_now_add=True)
    granted_by_proposal = models.ForeignKey(
        'execution.SkillProposal',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='grants_created',
    )

    class Meta:
        unique_together = [('project', 'skill_name')]
        indexes = [
            models.Index(
                fields=['project', 'skill_name'], name='psg_proj_name_idx',
            ),
        ]

    def __str__(self):
        return f'ProjectSkillGrant({self.project_id}, {self.skill_name})'


class PushSubscription(models.Model):
    """Browser Web Push subscription (P-G.4 P4).

    Created by the frontend after the user accepts
    ``Notification.requestPermission()`` and obtains a PushManager
    subscription. Backend uses ``pywebpush`` + VAPID keys to deliver
    "skill proposal ready" notifications.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='push_subscriptions',
    )
    endpoint = models.URLField(max_length=512, unique=True)
    p256dh_key = models.CharField(max_length=128)
    auth_key = models.CharField(max_length=64)
    user_agent = models.CharField(max_length=256, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['user'], name='pushsub_user_idx'),
        ]

    def __str__(self):
        return f'PushSubscription(user={self.user_id}, endpoint={self.endpoint[:40]}...)'


class SkillCreatorSession(models.Model):
    """Multi-turn dialogue session for the conversational Skill Wizard.

    Roadmap 阶段 2 G5: 用户通过对话(澄清需求 → 上传材料 → 生成 draft →
    触发测试 → 入库)创建 skill。
    """

    class Status(models.TextChoices):
        IN_PROGRESS = 'in_progress', 'In Progress'
        DRAFT_READY = 'draft_ready', 'Draft Ready'
        TESTING = 'testing', 'Testing'
        TEST_DONE = 'test_done', 'Test Done'
        PUBLISHED = 'published', 'Published'
        ABANDONED = 'abandoned', 'Abandoned'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='skill_creator_sessions',
    )
    tenant = models.ForeignKey(
        'tenants.Tenant', null=True, blank=True, on_delete=models.SET_NULL,
    )
    status = models.CharField(
        max_length=16, choices=Status.choices,
        default=Status.IN_PROGRESS, db_index=True,
    )
    history = models.JSONField(
        default=list,
        help_text='Turn-by-turn log: [{role: user|assistant, content: ..., action?: ...}].',
    )
    materials = models.JSONField(
        default=list,
        help_text='Uploaded materials: [{filename, oss_key, parsed: bool, ...}].',
    )
    draft_metadata = models.JSONField(
        default=dict,
        help_text='Accumulating skill metadata: name / description_short / hivecore_type / for_templates.',
    )
    draft_skill_md_body = models.TextField(blank=True, default='')
    published_skill_release = models.ForeignKey(
        SkillRelease, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='source_session',
    )
    test_run_summary = models.JSONField(default=dict)
    # P-G.5 Stage 3 — official skill-creator pipeline outputs
    preview_html_url = models.TextField(
        blank=True, default='',
        help_text='Signed OSS URL to the eval-viewer HTML for this session.',
    )
    benchmark = models.JSONField(
        default=dict, blank=True,
        help_text='benchmark.json content from skill-creator run.',
    )
    eval_log = models.JSONField(
        default=list, blank=True,
        help_text='SSE events history for audit + page-refresh recovery.',
    )
    workspace_oss_prefix = models.CharField(
        max_length=256, blank=True, default='',
        help_text='OSS prefix under hive-preview-cache for this session '
                  '(e.g., tenant-1/skill-foo/sessions/abc/).',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'status'])]


class SkillTestScenario(models.Model):
    """A test scenario for evaluating a skill (Roadmap 阶段 2 G2).

    Each :class:`SkillRelease` may have multiple named scenarios; each
    scenario is exercised by the 3-attempt protocol implemented by
    :class:`SkillTestRun` rows.
    """

    skill_release = models.ForeignKey(
        SkillRelease, on_delete=models.CASCADE,
        related_name='test_scenarios',
    )
    scenario_name = models.CharField(max_length=128, db_index=True)
    prompt = models.TextField(
        help_text='User-facing prompt that the test agent receives.',
    )
    expected_keywords = models.JSONField(
        default=list,
        help_text='List of expected substrings in the agent output (judge hint).',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('skill_release', 'scenario_name')]


class SkillTestRun(models.Model):
    """One execution of a SkillTestScenario inside skill-test ECI (G1+G2).

    Up to 3 runs per scenario form the protocol; LLM judge scores each
    run's output for downstream Wizard pass/fail logic.
    """

    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        RUNNING = 'running', 'Running'
        COMPLETED = 'completed', 'Completed'
        FAILED = 'failed', 'Failed'

    scenario = models.ForeignKey(
        SkillTestScenario, on_delete=models.CASCADE,
        related_name='runs',
    )
    attempt_index = models.PositiveSmallIntegerField(
        help_text='0-2 for the 3-attempt protocol.',
    )
    status = models.CharField(
        max_length=16, choices=Status.choices,
        default=Status.QUEUED, db_index=True,
    )
    eci_container_id = models.CharField(max_length=128, blank=True, default='')
    output = models.TextField(blank=True, default='')
    error = models.TextField(blank=True, default='')
    llm_score = models.FloatField(null=True, blank=True)
    llm_reason = models.TextField(blank=True, default='')
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [('scenario', 'attempt_index')]
        indexes = [models.Index(fields=['status'])]


class SkillAdoptionRecord(models.Model):
    """Per-round audit of which skills loaded onto which agents (G3).

    Written at agent-init time when the composer pushes a skill into a
    sidecar. ``invocation_count`` starts at 0 (placeholder); the agent's
    Stop hook posts the real count via /api/v1/skill-invocations/ before
    round close. ``was_helpful`` stays NULL until the daily LLM judge
    batch evaluates the round's transcript.
    """

    skill_release = models.ForeignKey(
        SkillRelease, on_delete=models.CASCADE,
        related_name='adoption_records',
    )
    project = models.ForeignKey(
        'api.Project', on_delete=models.CASCADE,
        related_name='skill_adoption_records',
    )
    round_seq = models.PositiveIntegerField()
    agent_runtime_id = models.CharField(max_length=128, db_index=True)
    was_helpful = models.BooleanField(
        null=True,
        help_text='NULL until evaluated by daily LLM batch.',
    )
    invocation_count = models.PositiveIntegerField(
        default=0,
        help_text=(
            'Times agent referenced this skill. 0 = placeholder written at '
            'round assembly; Stop hook accumulates the real count before round end.'
        ),
    )
    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        unique_together = [(
            'project', 'round_seq', 'agent_runtime_id', 'skill_release',
        )]
        indexes = [
            models.Index(fields=['skill_release', 'recorded_at']),
            models.Index(fields=['project', 'round_seq']),
        ]


class SkillDailyMetric(models.Model):
    """Daily rollup of adoption + LLM-judge scoring (G3 cold-start D4)."""

    skill_release = models.ForeignKey(
        SkillRelease, on_delete=models.CASCADE,
        related_name='daily_metrics',
    )
    date = models.DateField(db_index=True)
    invocation_count = models.PositiveIntegerField(default=0)
    helpful_count = models.PositiveIntegerField(default=0)
    llm_quality_score = models.FloatField(
        null=True,
        help_text='LLM-judge aggregate score over the day.',
    )
    common_failure_modes = models.JSONField(
        default=list,
        help_text='Top failure descriptions from LLM batch judge.',
    )
    credits_earned = models.PositiveIntegerField(
        default=0,
        help_text='Sum of price_credits × invocation_count for the day. '
                  'Author income before royalty cut.',
    )
    unique_users = models.PositiveIntegerField(
        default=0,
        help_text='Distinct end-users (Project.tenant_id) who invoked this '
                  'skill on this date.',
    )

    class Meta:
        unique_together = [('skill_release', 'date')]
        indexes = [models.Index(fields=['date', 'skill_release'])]


class PersonaProfile(models.Model):
    """Cross-domain agent behavioral persona profile.

    A persona captures a way of thinking, decision-making preferences, and
    work philosophy (e.g. "evidence-driven", "pragmatic-shipper"). Personas
    are orthogonal to domain (frontend / backend / design / etc.) and are
    loaded into ECI sidecar containers as Claude Code subagents via the
    official mechanism (``~/.claude/agents/<persona_id>.md`` + the
    ``claude --agent <persona_id>`` CLI flag).

    PersonaProfile is intentionally separate from ``SkillRelease``: a
    persona is not a "reusable technique" with bundle / OSS / scripts /
    references — it is plain markdown prompt body. Storing them together
    would conflate two distinct concepts in the UX layer too.

    The ``persona_id`` is the primary key and matches the basename written
    into ``~/.claude/agents/<id>.md`` inside sidecar containers. It is
    also the value stored in ``api.TeamMember.persona``.
    """

    persona_id = models.CharField(
        max_length=64, primary_key=True,
        help_text='Stable id like "evidence-driven" — used in '
                  'TeamMember.persona + Claude --agent flag.',
    )
    name = models.CharField(
        max_length=128,
        help_text='Human-readable name (e.g. "证据驱动型").',
    )
    description_short = models.CharField(
        max_length=256,
        help_text='One-line summary shown in 装配 UI candidates.',
    )
    body_markdown = models.TextField(
        help_text='Full persona prompt body. Loaded by Claude CLI as '
                  'a subagent (--agent <persona_id>).',
    )
    tags = models.JSONField(
        default=list, blank=True,
        help_text='Tags like ["defensive","backend-friendly",'
                  '"production"] for filtering / estimator hints.',
    )
    tier = models.CharField(
        max_length=16, default='production',
        choices=[
            ('production', 'production'),
            ('beta', 'beta'),
            ('experimental', 'experimental'),
            ('retired', 'retired'),
        ],
        help_text='Lifecycle stage: production/beta/experimental/retired.',
    )
    is_active = models.BooleanField(
        default=True,
        help_text='Set to False to hide this persona from the assembly UI '
                  'without deleting it.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['persona_id']
        verbose_name = 'Persona Profile'
        verbose_name_plural = 'Persona Profiles'

    def __str__(self) -> str:
        return f'{self.persona_id} ({self.name})'


class ScheduledRound(TenantModelMixin):
    """A subscription-style recurring execution schedule for a project.

    Fires a new :class:`ExecutionRound` for its project on a fixed
    interval.  This is the v1 (interval-based) form of scheduled
    execution — the ``requirement_template`` is used verbatim as the
    round's ``requirement_text`` on each firing.  A cron-expression
    form is intentionally deferred to avoid pulling ``croniter`` into
    the minimal dependency set.

    Dispatch is driven by the Celery Beat task
    ``execution.scheduled_rounds.dispatch_scheduled_rounds`` (every 5
    minutes).  Firing is guarded so scheduled rounds never stack on top
    of an in-flight round, never fire when the tenant's balance is
    exhausted, and auto-pause after too many consecutive failures.

    Attributes:
        project (`api.Project`):
            The project each fired round belongs to.
        name (`str`):
            Human-readable schedule name shown in the UI.
        requirement_template (`str`):
            Verbatim requirement text used for every fired round.
        options (`dict`):
            Passed through to ``ExecutionRound.options``.  The
            dispatcher merges platform defaults under any keys set
            here, so an empty dict yields the standard option set.
        interval_minutes (`int`):
            Minimum spacing between fired rounds, in minutes.
        enabled (`bool`):
            Whether the schedule is active.  Auto-set to False when
            ``consecutive_failures`` reaches ``max_consecutive_failures``.
        next_run_at (`datetime`):
            Earliest time the next round may fire.  Advanced by
            ``interval_minutes`` after every dispatch decision.
        last_round_id (`str`):
            UUID (as string) of the most recently fired ExecutionRound;
            used to reconcile the previous round's outcome into
            ``consecutive_failures``.
        consecutive_failures (`int`):
            Count of consecutively-failed fired rounds.  Reset to 0 on
            a completed round.
        max_consecutive_failures (`int`):
            Threshold at which the schedule auto-pauses.
        bundle_version (`str`):
            Optional ``BundleRelease.version`` pin for fired rounds.
            Empty string uses the current production bundle.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        'api.Project',
        on_delete=models.CASCADE,
        related_name='scheduled_rounds',
    )

    name = models.CharField(max_length=200)
    requirement_template = models.TextField(
        help_text='Verbatim requirement_text used for every fired round',
    )
    options = models.JSONField(
        default=dict,
        help_text='Passed through to ExecutionRound.options; dispatcher '
                  'merges platform defaults under these keys',
    )

    interval_minutes = models.PositiveIntegerField(
        help_text='Minimum spacing between fired rounds, in minutes',
    )
    enabled = models.BooleanField(default=True)
    next_run_at = models.DateTimeField(
        db_index=True,
        help_text='Earliest time the next round may fire',
    )

    last_round_id = models.CharField(
        max_length=255, blank=True, default='',
        help_text='UUID of the most recently fired ExecutionRound',
    )
    consecutive_failures = models.PositiveIntegerField(default=0)
    max_consecutive_failures = models.PositiveIntegerField(
        default=3,
        help_text='Auto-pause (enabled=False) once reached',
    )

    bundle_version = models.CharField(
        max_length=64, blank=True, default='',
        help_text='Optional BundleRelease.version pin for fired rounds '
                  '(empty = current production)',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['enabled', 'next_run_at']),
            models.Index(fields=['project']),
        ]

    def __str__(self) -> str:
        state = 'on' if self.enabled else 'off'
        return f'ScheduledRound<{self.name}> [{state}] every {self.interval_minutes}m'
