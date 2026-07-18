"""
HiveCore API Models

Data models for the HiveCore multi-agent orchestration system.
"""

import uuid

from django.conf import settings
from django.db import models


class Agent(models.Model):
    """Agent (AI assistant) model.

    Supports three types of agents:
    - predefined: System agents loaded from manifest files
    - metaso: Dynamically generated agents with Metaso knowledge bases
    - custom: User-created custom agents

    Predefined agents are shared across all tenants.
    Metaso and custom agents are tenant-scoped.
    """

    class SourceType(models.TextChoices):
        """Agent source type."""
        PREDEFINED = "predefined", "Predefined Agent"  # Loaded from manifest
        METASO = "metaso", "Metaso Agent"  # Dynamically generated with KB
        CUSTOM = "custom", "Custom Agent"  # User-created

    # === Basic Info ===
    name = models.CharField(max_length=100, verbose_name="Agent name")
    agent_no = models.CharField(
        max_length=50, unique=True, verbose_name="Agent number (e.g., Agent No.1)"
    )
    duty = models.CharField(max_length=200, verbose_name="Agent duty/role")
    detail = models.TextField(verbose_name="Agent capability details")
    preview = models.TextField(blank=True, verbose_name="Preview content/deliverables")
    avatar = models.URLField(blank=True, verbose_name="Avatar URL")
    cost_per_min = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name="Cost per minute ($)"
    )

    # === Source Type & Identity ===
    source_type = models.CharField(
        max_length=20,
        choices=SourceType.choices,
        default=SourceType.PREDEFINED,
        verbose_name="Agent source type",
        help_text="predefined=system agent, metaso=dynamic with KB, custom=user-created",
    )
    runtime_agent_id = models.CharField(
        max_length=100,
        blank=True,
        db_index=True,
        verbose_name="Runtime agent ID",
        help_text="Unique runtime identifier (e.g., metaso_frontend_abc123)",
    )

    # === Configuration ===
    profile_json = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Agent profile JSON",
        help_text="Full agent configuration including tags, domains, system_prompt, search_query",
    )
    manifest_path = models.CharField(
        max_length=500,
        blank=True,
        verbose_name="Manifest file path",
        help_text="Path to manifest.json for predefined agents",
    )
    manifest_json = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Agent manifest",
        help_text="Complete AgentManifest snapshot (from manifest.to_dict())",
    )

    # === Tags & Domains (for search/matching) ===
    tags = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Agent tags",
        help_text="List of tags describing capabilities (e.g., ['python', 'django', 'rest_api'])",
    )
    domains = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Agent domains",
        help_text="List of domains (e.g., ['backend', 'database'])",
    )

    # === Knowledge Base ===
    knowledge_collection = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Knowledge collection name",
        help_text="Collection name in pgvector for this agent's knowledge base",
    )
    knowledge_initialized = models.BooleanField(
        default=False,
        verbose_name="Knowledge base initialized",
        help_text="Whether the knowledge base has been built",
    )
    knowledge_initialized_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Knowledge initialization time",
    )
    base_skills_md = models.TextField(
        blank=True,
        default="",
        verbose_name="Accumulated SKILL.md",
        help_text="SKILL.md content accumulated from successful executions (creator base layer)",
    )

    # === Template (work mode) ===
    class TemplateType(models.TextChoices):
        """Agent template type — defines work mode, not domain knowledge."""
        CODE_BACKEND = "code-backend", "Code Backend"
        CODE_FRONTEND = "code-frontend", "Code Frontend"
        DESIGN = "design", "Design"
        RESEARCH = "research", "Research"

    template = models.CharField(
        max_length=30,
        choices=TemplateType.choices,
        default=TemplateType.CODE_FRONTEND,
        verbose_name="Agent template",
        help_text="Work mode template (code-backend, code-frontend, design, research)",
    )

    # === Tenant (for metaso/custom agents) ===
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='owned_agents',
        verbose_name="Owner tenant",
        help_text="Owner tenant for metaso/custom agents (null for predefined)",
    )

    # === Timestamps ===
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Agent"
        verbose_name_plural = "Agents"
        ordering = ["agent_no"]
        indexes = [
            models.Index(fields=["source_type"]),
            models.Index(fields=["runtime_agent_id"]),
            models.Index(fields=["tenant", "source_type"]),
        ]

    # Pre-designed placeholder avatars hosted on CDN
    _DEFAULT_AVATARS = [
        "Avatar-14.png", "Avatar-23.png", "Avatar-30.png", "Avatar-8.png",
        "Avatar-9.png", "Frame_1.png", "Frame_11.png", "Frame_12.png",
        "Frame_15.png", "Frame_16.png", "Frame_17.png", "Frame_18.png",
        "Frame_19.png", "Frame_2.png", "Frame_21.png", "Frame_24.png",
        "Frame_26.png", "Frame_3.png", "Frame_4.png", "Frame_5.png",
        "Frame_7.png", "Group_9.png",
    ]

    def save(self, *args, **kwargs):
        """Assign a random default avatar if none is set."""
        if not self.avatar:
            import random
            avatar_base = getattr(
                settings, "AVATAR_BASE_URL", "/static/avatars"
            )
            filename = random.choice(self._DEFAULT_AVATARS)
            self.avatar = f"{avatar_base}/{filename}"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.agent_no} - {self.name}"

    @property
    def is_metaso(self) -> bool:
        """Check if this is a Metaso agent."""
        return self.source_type == self.SourceType.METASO

    @property
    def search_query(self) -> str:
        """Get the search query for knowledge base construction."""
        return self.profile_json.get("search_query", "")

    @property
    def system_prompt(self) -> str:
        """Get the system prompt for this agent."""
        return self.profile_json.get("system_prompt", "")


class Project(models.Model):
    """Project model.

    Projects are tenant-scoped. All related data (conversations, tasks, etc.)
    are isolated by tenant through the project relationship.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    class Phase(models.TextChoices):
        """Project workflow phases (四个阶段)."""
        CONVERSATION = "conversation", "需求对话"      # 阶段1: 对话澄清需求
        TEAM_BUILDING = "team_building", "团队组建"    # 阶段2: 选择/确认Agent团队
        WORKING = "working", "工作中"                  # 阶段3: Agent执行任务
        DELIVERY = "delivery", "交付"                  # 阶段4: 交付产物

    class ArtifactType(models.TextChoices):
        """Type of deliverable the project should produce."""
        WEB = "web", "Web应用"           # HTML/CSS/JS web application
        DOCUMENT = "document", "文档"     # Markdown/text document, plan, report
        CODE = "code", "代码"             # Standalone code/script/library
        DESIGN = "design", "设计"         # UI/UX design prototype

    # Tenant isolation
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        related_name='projects',
        null=True,  # Allow null for existing data during migration
        blank=True,
        verbose_name='Tenant'
    )

    class DeploymentTopology(models.TextChoices):
        """Runtime topology of the project."""
        STATIC = "static", "纯静态"              # Browser-only, no server process
        SERVER = "server", "需要服务端"           # At least one server process
        MULTI_SERVICE = "multi_service", "多服务"  # Multiple cooperating services

    artifact_type = models.CharField(
        max_length=20,
        choices=ArtifactType.choices,
        blank=True,
        default="",
        verbose_name="Deliverable type",
        help_text="AA 在对话阶段判定的交付物类型 (web/document/code/design)，空值表示尚未判定"
    )
    deployment_topology = models.CharField(
        max_length=20,
        choices=DeploymentTopology.choices,
        blank=True,
        default="",
        verbose_name="Deployment topology",
        help_text="AA 在对话阶段判定的部署拓扑 (static/server/multi_service)，空值表示尚未判定"
    )
    deliverables = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Expected deliverables",
        help_text='AA 在对话阶段生成的预计交付物清单 [{"name": "...", "format": "...", "description": "..."}]'
    )

    is_private = models.BooleanField(
        default=False,
        verbose_name="Private project",
        help_text="Private projects are only visible to the owning tenant.",
    )

    # LLM provider override (consumed by orchestration.tasks._get_llm_config).
    # When set, this config wins over AWS Secret + env var fallbacks for
    # sandbox-llm (Claude Code + Roundtable). Acceptance still uses
    # ACCEPTANCE_LLM_* env vars independently so multimodal scoring
    # continues on a vision-capable model (e.g. qwen3.5-plus) while the
    # coding side can be swapped to DeepSeek / GLM / etc.
    #
    # Supports two shapes:
    #
    #  1) Single active profile (simplest):
    #       {
    #         "base_url": "https://api.deepseek.com/anthropic",
    #         "api_key": "sk-...",
    #         "model": "deepseek-v4-pro"
    #       }
    #
    #  2) Multi-profile with active selector (recommended — no config loss
    #     when switching):
    #       {
    #         "active": "deepseek-v4-pro",
    #         "profiles": {
    #           "qwen-dashscope": {"base_url": "...", "api_key": "...",
    #                              "model": "qwen3.5-plus"},
    #           "deepseek-v4-pro": {"base_url": "https://api.deepseek.com/anthropic",
    #                               "api_key": "sk-...",
    #                               "model": "deepseek-v4-pro"},
    #         }
    #       }
    #
    # Switch via Django admin (edit JSON) or shell
    # (`Project.objects.filter(id=335).update(llm_config=...)`). Takes
    # effect on the next fire — no celery restart required because
    # `_get_llm_config` reads this field every time a round starts.
    llm_config = models.JSONField(
        null=True,
        blank=True,
        default=None,
        verbose_name="LLM provider override",
        help_text=(
            "sandbox-llm 切换配置。支持 {base_url, api_key, model} 单 profile "
            "或 {active: name, profiles: {...}} 多 profile。空值走 AWS Secret / "
            ".env fallback(保持 qwen3.5-plus)。Acceptance 独立,不受此字段影响。"
        ),
    )

    name = models.CharField(max_length=200, verbose_name="Project name")
    description = models.TextField(blank=True, verbose_name="Project description")
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT
    )
    phase = models.CharField(
        max_length=20,
        choices=Phase.choices,
        default=Phase.CONVERSATION,
        verbose_name="Current workflow phase"
    )
    # 主对话（需求澄清对话）
    main_conversation = models.OneToOneField(
        'Conversation',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='as_main_project',
        verbose_name="Main conversation for requirements"
    )
    member_count = models.IntegerField(default=0, verbose_name="Team member count")
    run_time = models.CharField(
        max_length=50, blank=True, verbose_name="Total run time"
    )
    credits_usage = models.IntegerField(default=0, verbose_name="Credits used")
    total_cost = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name="Total cost ($)"
    )
    progress = models.IntegerField(default=0, verbose_name="Progress percentage (0-100)")

    # ============ 执行数据快照 ============
    # 存储最后一次执行完成时的数据，用于交付页面展示
    latest_execution_round_id = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        verbose_name="Latest execution round ID",
        help_text="最后一次执行的轮次ID (execution.ExecutionRound.id)"
    )
    execution_snapshot = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Execution data snapshot",
        help_text="执行完成时的数据快照，包含进度、agent事件、工件等"
    )
    dependencies = models.JSONField(
        default=list,
        blank=True,
        null=True,
        verbose_name="Requirement dependencies",
        help_text='需求间依赖关系 [{"from": "REQ-001", "to": "REQ-002"}, ...]'
    )
    team_plan = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Team plan from team_estimator",
        help_text="api.team_estimator 生成的角色快照: [{name, brief, assigned_requirement_ids}]"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Project"
        verbose_name_plural = "Projects"
        ordering = ["-created_at"]

    def __str__(self):
        return self.name


class Conversation(models.Model):
    """Conversation session model."""

    class SourceType(models.TextChoices):
        UPLOAD_DOC = "upload_doc", "上传文档"
        MEMORY = "memory", "读取记忆"
        COMMUNITY = "community", "社区论坛"
        NO_DATA = "no_data", "无数据来源"

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="conversations",
        null=True,
        blank=True,
    )
    title = models.CharField(max_length=200, blank=True, verbose_name="Conversation title")
    source_type = models.CharField(
        max_length=20,
        choices=SourceType.choices,
        blank=True,
        verbose_name="Data source type",
    )
    first_user_message = models.TextField(
        blank=True, verbose_name="First user message (for quick display)"
    )
    completeness_assessment = models.JSONField(
        null=True,
        blank=True,
        verbose_name="Requirement completeness assessment",
        help_text="Latest assessment of requirement completeness from AA",
    )
    coupling_assessment = models.JSONField(
        null=True,
        blank=True,
        verbose_name="Coupling estimate assessment",
        help_text="Latest coupling estimator output: tier, expected_convergence, archetype, reasoning, split_recommendations, true_conflict_centrals",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_conversations",
        verbose_name="Created by user",
    )
    is_pinned = models.BooleanField(default=False, verbose_name="Pinned by user")
    pinned_at = models.DateTimeField(
        null=True, blank=True, verbose_name="Pin timestamp"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Conversation"
        verbose_name_plural = "Conversations"
        ordering = ["-is_pinned", "-pinned_at", "-created_at"]

    def __str__(self):
        return self.title or f"Conversation {self.id}"


class Message(models.Model):
    """Chat message model.

    For Anthropic Tool Use API, assistant messages may contain tool_use blocks.
    We store tool_use_id and tool_use_input to reconstruct the full message
    history for multi-turn conversations.
    """

    class MessageType(models.TextChoices):
        USER = "user", "User"
        ASSISTANT = "assistant", "Assistant"

    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="messages"
    )
    type = models.CharField(max_length=20, choices=MessageType.choices)
    content = models.TextField(verbose_name="Message content")
    # Tool use fields for Anthropic API compatibility
    tool_use_id = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Tool use ID",
        help_text="ID of the tool_use block from assistant response",
    )
    tool_use_input = models.JSONField(
        null=True,
        blank=True,
        verbose_name="Tool use input",
        help_text="JSON input passed to the tool (e.g., save_requirements)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Message"
        verbose_name_plural = "Messages"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.type}: {self.content[:50]}..."


class MessageAttachment(models.Model):
    """Attachment for a chat message.

    Links uploaded files to messages, allowing users to reference files
    in their conversations with the AA assistant.
    """

    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="attachments",
        verbose_name="Parent message",
    )
    file = models.ForeignKey(
        'File',
        on_delete=models.CASCADE,
        related_name="message_attachments",
        verbose_name="Attached file",
    )
    # Cached file info for quick access
    filename = models.CharField(max_length=255, verbose_name="File name")
    file_type = models.CharField(max_length=50, verbose_name="File type")
    # AI-generated summary for complex files (PDFs, images, etc.)
    summary = models.TextField(blank=True, verbose_name="AI summary of file content")
    # Extracted text content for text-based files
    text_content = models.TextField(blank=True, verbose_name="Extracted text content")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Message Attachment"
        verbose_name_plural = "Message Attachments"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.filename} attached to message {self.message_id}"


class Requirement(models.Model):
    """Requirement model."""

    class RequirementType(models.TextChoices):
        REQUIREMENT = "requirement", "Requirement"
        DELIVERY_STANDARD = "delivery_standard", "Delivery Standard"
        CONSTRAINT = "constraint", "Constraint"
        PREFERENCE = "preference", "Preference"

    class RequirementStatus(models.TextChoices):
        ACTIVE = "active", "Active"
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="requirements",
        null=True,
        blank=True,
    )
    content = models.TextField(verbose_name="Requirement content")
    type = models.CharField(
        max_length=30,
        choices=RequirementType.choices,
        default=RequirementType.REQUIREMENT,
    )
    status = models.CharField(
        max_length=20,
        choices=RequirementStatus.choices,
        default=RequirementStatus.ACTIVE,
        verbose_name="Requirement status",
    )
    role = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Assigned role",
        help_text="Role name assigned during requirement analysis (e.g. 前端开发)",
    )
    technologies = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Inferred technologies",
        help_text="Technology stack inferred by Chat LLM (e.g. ['React', 'Django'])",
    )
    is_implicit = models.BooleanField(
        default=False,
        verbose_name="Is implicit requirement",
        help_text="Whether this requirement was derived by system, not explicitly stated by user",
    )
    reason = models.TextField(
        blank=True,
        default="",
        verbose_name="Derivation reason",
        help_text="Why this implicit requirement was derived",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Requirement"
        verbose_name_plural = "Requirements"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.content[:50]}..."


class DeliveryStandard(models.Model):
    """Delivery standard for a requirement."""

    requirement = models.ForeignKey(
        Requirement, on_delete=models.CASCADE, related_name="delivery_standards"
    )
    content = models.TextField(verbose_name="Delivery standard content")
    order = models.IntegerField(default=0, verbose_name="Display order")

    class Meta:
        verbose_name = "Delivery Standard"
        verbose_name_plural = "Delivery Standards"
        ordering = ["order"]

    def __str__(self):
        return f"{self.content[:50]}..."


class Department(models.Model):
    """Department within a project for hierarchical management."""

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=100, verbose_name="Department name")
    description = models.TextField(blank=True, default="")
    requirements = models.ManyToManyField("Requirement", blank=True, related_name="departments")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("project", "name")]
        verbose_name = "Department"
        verbose_name_plural = "Departments"
        ordering = ["name"]

    # Use project_id instead of project.name to avoid an extra DB query.
    def __str__(self) -> str:
        return f"{self.project_id}:{self.name}"


class TeamMember(models.Model):
    """Project team member (Agent assignment)."""

    class MemberStatus(models.TextChoices):
        COMPLETE = "Complete", "Complete"
        ERROR = "Error", "Error"
        WORKING = "Working", "Working"
        AWAIT = "Await", "Await"

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="team_members"
    )
    agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="assignments",
        help_text=(
            "Legacy FK kept during Phase 3 transition. New rows skip the "
            "Agent table entirely — runtime data lives in the flat "
            "agent_no/agent_name/duty/template fields below. Existing rows "
            "retain their FK so old admin/audit queries keep working."
        ),
    )
    role = models.CharField(max_length=100, blank=True, verbose_name="Role in project")
    status = models.CharField(
        max_length=20, choices=MemberStatus.choices, default=MemberStatus.AWAIT
    )
    time_spent = models.CharField(max_length=50, blank=True, verbose_name="Time spent")
    cost = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name="Cost ($)"
    )
    progress = models.IntegerField(default=0, verbose_name="Current progress")
    progress_total = models.IntegerField(default=100, verbose_name="Total progress")
    joined_at = models.DateTimeField(auto_now_add=True)
    department = models.ForeignKey(
        "Department", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="members", verbose_name="Assigned department",
    )
    is_dept_manager = models.BooleanField(default=False, verbose_name="Is department manager")
    is_qa = models.BooleanField(default=False, verbose_name="Is QA agent")
    # P-G.1: persona — user-selected during 装配阶段 (HomeV2 team picker).
    # Propagated to sidecar via AGENT_PERSONA env, consumed by
    # executor._build_prompt as "## Persona" section.  Empty string =
    # legacy V1 record (no persona chosen).
    persona = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name="Persona ID",
        help_text=(
            "User-selected persona identifier (P-G 装配 UI). Resolved "
            "to full markdown text by orchestration.persona_registry "
            "and injected into the sidecar's Claude Code system prompt "
            "via AGENT_PERSONA env."
        ),
    )

    # --- Persona-as-subagent Phase 1 (shadow write) -------------------
    # Flat copies of fields currently sourced from ``self.agent``.
    # Goal: kill per-project ``Agent`` rows by giving ``TeamMember`` all
    # the runtime data it needs. Filled by ``confirm_team`` alongside
    # the legacy ``Agent.objects.create`` until Phase 2 migrates the
    # ~50 ``tm.agent.X`` read sites and Phase 3 drops the FK.
    agent_no = models.CharField(
        max_length=64, blank=True, default="",
        verbose_name="Agent runtime id (flat)",
        help_text=(
            "Runtime identifier e.g. 'Agent-134-1-a9f9b6'. Mirrors "
            "Agent.agent_no during shadow-write so consumers can stop "
            "joining through the FK."
        ),
    )
    agent_name = models.CharField(
        max_length=100, blank=True, default="",
        verbose_name="Agent display name (flat)",
        help_text="Mirrors Agent.name during shadow-write.",
    )
    duty = models.CharField(
        max_length=200, blank=True, default="",
        verbose_name="Agent duty (flat)",
        help_text="Mirrors Agent.duty during shadow-write.",
    )
    template = models.CharField(
        max_length=64, blank=True, default="",
        verbose_name="Agent template (flat)",
        help_text=(
            "Mirrors Agent.template — used by orchestrator to pick "
            "deployable repo bucket / system prompt category."
        ),
    )

    # --- Persona-as-subagent Phase 4 (profile_json migration) ---------
    # These flatten the *remaining* Agent fields that 8 downstream
    # services (agent_embedding / agent_sync / agent_loader /
    # orchestration.tasks / hive_toolkit) still read off the FK.
    # Once Phase 4 finishes migrating those services, confirm_team can
    # finally stop creating per-project Agent rows.
    runtime_agent_id = models.CharField(
        max_length=100, blank=True, default="",
        db_index=True,
        verbose_name="Runtime agent ID (flat)",
        help_text="Mirrors Agent.runtime_agent_id (e.g. 'metaso_abc123').",
    )
    source_type = models.CharField(
        max_length=20, blank=True, default="metaso",
        verbose_name="Agent source type (flat)",
        help_text=(
            "Mirrors Agent.source_type — predefined / metaso / custom. "
            "Per-project rows created by confirm_team are 'metaso'."
        ),
    )
    knowledge_collection = models.CharField(
        max_length=100, blank=True, default="",
        verbose_name="Knowledge collection (flat)",
        help_text="Mirrors Agent.knowledge_collection (pgvector namespace).",
    )
    knowledge_initialized = models.BooleanField(
        default=False,
        verbose_name="Knowledge collection initialized (flat)",
        help_text="Mirrors Agent.knowledge_initialized.",
    )
    tags = models.JSONField(
        default=list, blank=True,
        verbose_name="Agent tags (flat)",
        help_text="Mirrors Agent.tags (list of capability tags).",
    )
    domains = models.JSONField(
        default=list, blank=True,
        verbose_name="Agent domains (flat)",
        help_text="Mirrors Agent.domains (list of domain labels).",
    )
    profile_json = models.JSONField(
        default=dict, blank=True,
        verbose_name="Agent profile JSON (flat)",
        help_text=(
            "Mirrors Agent.profile_json — system_prompt / "
            "assigned_requirements / mcp_configs / skills_search_queries"
            " / skill_ids / search_query. Read by 8+ services after "
            "Phase 4."
        ),
    )
    # --- Persona-as-subagent Phase 6 ---------------------------------
    # base_skills_md is the only Agent field _collect_team_members still
    # consulted via the FK after Phase 4. It's enriched at end-of-round
    # by tasks._maybe_writeback_skill_md so the *next* round picks up
    # the agent's accumulated SKILL.md. Moving it onto TeamMember
    # closes the last per-project Agent dependency.
    base_skills_md = models.TextField(
        blank=True, default="",
        verbose_name="Accumulated SKILL.md (flat)",
        help_text=(
            "Mirrors Agent.base_skills_md — enriched skill markdown "
            "carried forward across rounds. Written by "
            "tasks._maybe_writeback_skill_md after a round completes."
        ),
    )

    class Meta:
        verbose_name = "Team Member"
        verbose_name_plural = "Team Members"
        ordering = ["joined_at"]
        constraints = [
            # New natural key once the Agent FK is gone: a project may not
            # carry the same agent_no twice. Conditional so legacy rows
            # with empty agent_no (pre-Phase 1 backfill) don't collide.
            models.UniqueConstraint(
                fields=["project", "agent_no"],
                condition=~models.Q(agent_no=""),
                name="teammember_unique_project_agent_no",
            ),
        ]

    def __str__(self):
        no = self.agent_no or (self.agent.agent_no if self.agent_id else f"TM#{self.pk}")
        return f"{no} in {self.project.name}"


class Task(models.Model):
    """Task item for project monitoring."""

    class TaskStatus(models.TextChoices):
        COMPLETE = "Complete", "Complete"
        ERROR = "Error", "Error"
        WORKING = "Working", "Working"
        AWAIT = "Await", "Await"

    class AgentType(models.TextChoices):
        FE = "FE", "Frontend"
        BE = "BE", "Backend"
        PM = "PM", "Project Manager"
        QA = "QA", "Quality Assurance"
        DESIGN = "Design", "Design"

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="tasks"
    )
    agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, related_name="tasks"
    )
    title = models.CharField(max_length=200, verbose_name="Task title")
    status = models.CharField(
        max_length=20, choices=TaskStatus.choices, default=TaskStatus.AWAIT
    )
    agent_type = models.CharField(
        max_length=20, choices=AgentType.choices, blank=True, verbose_name="Agent type"
    )
    time_spent = models.CharField(max_length=50, blank=True, verbose_name="Time spent")
    cost = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name="Cost ($)"
    )
    progress = models.IntegerField(default=0, verbose_name="Current progress")
    progress_total = models.IntegerField(default=100, verbose_name="Total progress")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Task"
        verbose_name_plural = "Tasks"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.title} ({self.status})"


class AgentThinking(models.Model):
    """Agent thinking process for the detail panel."""

    # Phase 8: nullable for Phase-5 TM compatibility.
    agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="thinkings"
    )
    agent_no = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        help_text="Runtime agent_no copied from TeamMember.agent_no.",
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="agent_thinkings"
    )
    content = models.TextField(verbose_name="Thinking content")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Agent Thinking"
        verbose_name_plural = "Agent Thinkings"
        ordering = ["-created_at"]

    def __str__(self):
        no = self.agent_no or (self.agent.agent_no if self.agent_id else f"AT#{self.pk}")
        return f"{no} thinking in {self.project.name}"


class AgentTaskItem(models.Model):
    """Agent task board items for the detail panel."""

    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting"
        WORKING = "working", "Working"
        DONE = "done", "Done"
        ERROR = "error", "Error"

    # Phase 8: nullable so Phase-5 TeamMembers (agent_id=None) can still
    # have task items dual-written. ``project`` + ``agent_no`` (added
    # below) is the new natural locator.
    agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="task_items",
    )
    agent_no = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        help_text=(
            "Runtime agent_no copied from TeamMember.agent_no so consumers "
            "can find the task item without joining through the Agent FK "
            "(which is null for Phase-5 rows)."
        ),
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="agent_task_items"
    )
    # Stable upsert key, sourced from sidecar's board_task_id
    # (``<agent_id>/<subtask_id>``).  R4 plan publish + per-task start /
    # complete artifacts all carry the same value, so the row is updated
    # in place instead of duplicated when descriptions get augmented
    # with runtime context.
    task_uid = models.CharField(
        max_length=128, blank=True, default="", db_index=True,
    )
    category = models.CharField(max_length=100, verbose_name="Task category (e.g., A. 项目启动)")
    content = models.TextField(verbose_name="Task item content")
    is_checked = models.BooleanField(default=False, verbose_name="Is checked")
    # WorkSpace gantt + WorkDetail subtask progress fields.
    # ``status`` is the precise phase; ``is_checked`` is kept for
    # backwards-compat and is auto-flipped when status becomes DONE.
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.WAITING,
        db_index=True, verbose_name="Task lifecycle status",
    )
    progress = models.IntegerField(
        default=0, verbose_name="Subtask progress (0-100)",
    )
    duration_minutes = models.IntegerField(
        null=True, blank=True, verbose_name="Estimated/elapsed duration in minutes",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    order = models.IntegerField(default=0, verbose_name="Display order")
    # Inner round number — single round_id can have multiple inner
    # rounds (Round 1 = 首轮, Round N>1 = 增量轮 / fix round). Each row
    # is tagged with the inner round it was produced in. Default=1 lets
    # legacy rows fall back to "首轮" until they get a real tag.
    inner_round_number = models.IntegerField(
        default=1, db_index=True,
        verbose_name="Inner round number (1=首轮, 2+=增量轮)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Agent Task Item"
        verbose_name_plural = "Agent Task Items"
        ordering = ["category", "order"]

    def __str__(self):
        no = self.agent_no or (self.agent.agent_no if self.agent_id else f"AT#{self.pk}")
        return f"{no}: {self.content[:30]}..."


class AgentCollaboration(models.Model):
    """Agent collaboration messages for the detail panel."""

    class Direction(models.TextChoices):
        RECEIVED = "received", "Received"
        SENT = "sent", "Sent"

    # Phase 8: nullable for Phase-5 TM compatibility.
    agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="collaborations"
    )
    agent_no = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        help_text="Runtime agent_no copied from TeamMember.agent_no.",
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="agent_collaborations"
    )
    direction = models.CharField(
        max_length=20, choices=Direction.choices, default=Direction.RECEIVED
    )
    from_agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="sent_collaborations", verbose_name="From agent (for received)"
    )
    to_agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="received_collaborations", verbose_name="To agent (for sent)"
    )
    # WorkSpace Mailbox shows mails by title; the runtime can pass a
    # title explicitly, otherwise pubsub derives one from content head.
    title = models.CharField(
        max_length=200, blank=True, default="",
        verbose_name="Mail subject for inbox/outbox display",
    )
    content = models.TextField(verbose_name="Message content")
    # Inner round (1 = 首轮, 2+ = 增量轮) — same semantics as
    # ``AgentTaskItem.inner_round_number``. Lets the V2 RoundTable
    # sidebar filter collab history by round when displaying past
    # consensus messages.
    inner_round_number = models.IntegerField(
        default=1, db_index=True,
        verbose_name="Inner round number (1=首轮, 2+=增量轮)",
    )

    class Tag(models.TextChoices):
        DISCUSSION = "discussion", "Discussion"
        OUTPUT = "output", "Output"
        DECISION = "decision", "Decision"

    tag = models.CharField(
        max_length=20, choices=Tag.choices, default=Tag.DISCUSSION,
        verbose_name="Collaboration message category (讨论/产出/决策)",
    )
    # C1: round-table phase tag (consensus_r1/consensus_r2/consensus_r3/
    # consensus_r3_final) threaded through from _publish_consensus_collab's
    # ``phase`` kwarg so the frontend can filter round-table history by
    # stage without re-parsing content.
    phase = models.CharField(
        max_length=40, blank=True, default="", db_index=True,
        verbose_name="Round-table phase tag (consensus_r1/r2/r3/r3_final)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Agent Collaboration"
        verbose_name_plural = "Agent Collaborations"
        ordering = ["created_at"]

    def __str__(self):
        no = self.agent_no or (self.agent.agent_no if self.agent_id else f"AC#{self.pk}")
        return f"{no} {self.direction}: {self.content[:30]}..."


class Folder(models.Model):
    """Folder model for file management."""

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="folders",
        null=True, blank=True,
    )
    name = models.CharField(max_length=200, verbose_name="Folder name")
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True,
        related_name="children", verbose_name="Parent folder"
    )
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="created_folders", verbose_name="Created by user",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Folder"
        verbose_name_plural = "Folders"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def get_path(self):
        """Get full path of folder."""
        if self.parent:
            return f"{self.parent.get_path()}/{self.name}"
        return self.name


class File(models.Model):
    """File model for file management."""

    class Source(models.TextChoices):
        USER_UPLOAD = "user_upload", "User Upload"
        EXECUTION = "execution", "Execution"
        DESIGN = "design", "Design"

    class FileType(models.TextChoices):
        DOCUMENT = "document", "Document"
        IMAGE = "image", "Image"
        VIDEO = "video", "Video"
        SPREADSHEET = "spreadsheet", "Spreadsheet"
        PRESENTATION = "presentation", "Presentation"
        CODE = "code", "Code"
        OTHER = "other", "Other"

    class ContentStatus(models.TextChoices):
        PENDING_UPLOAD = "pending_upload", "Pending Upload"
        UPLOADED = "uploaded", "Uploaded"
        PROCESSING = "processing", "Processing"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="files",
        null=True, blank=True,
    )
    folder = models.ForeignKey(
        Folder, on_delete=models.CASCADE, null=True, blank=True,
        related_name="files", verbose_name="Parent folder"
    )
    name = models.CharField(max_length=200, verbose_name="File name")
    source = models.CharField(
        max_length=20, choices=Source.choices, default=Source.USER_UPLOAD,
        db_index=True, verbose_name="File source",
    )
    file_type = models.CharField(
        max_length=20, choices=FileType.choices, default=FileType.OTHER
    )
    size = models.BigIntegerField(default=0, verbose_name="File size in bytes")
    mime_type = models.CharField(max_length=100, blank=True, verbose_name="MIME type")
    url = models.URLField(blank=True, verbose_name="File URL or path")
    s3_key = models.CharField(
        max_length=500, blank=True, db_index=True,
        verbose_name="Cloud storage object key",
    )
    uploaded_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="uploaded_files", verbose_name="Uploaded by user",
    )
    thumbnail_url = models.URLField(blank=True, verbose_name="Thumbnail URL")
    description = models.TextField(blank=True, verbose_name="File description")
    # Content extraction fields
    content_status = models.CharField(
        max_length=20,
        choices=ContentStatus.choices,
        default=ContentStatus.PENDING_UPLOAD,
        verbose_name="Content extraction status",
    )
    extracted_text = models.TextField(
        blank=True, verbose_name="Full extracted text (Markdown)"
    )
    content_summary = models.TextField(
        blank=True, verbose_name="AI-generated content summary"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "File"
        verbose_name_plural = "Files"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def get_path(self):
        """Get full path of file."""
        if self.folder:
            return f"{self.folder.get_path()}/{self.name}"
        return self.name


class ProjectDecision(models.Model):
    """Project-level decision record.

    Tracks technology choices, architecture decisions, and other
    project-level decisions made by agents. Corresponds to AgentScope's
    ProjectMemory.record_decision().

    Example:
        - category: tech_stack, key: frontend_framework, value: Vue 3
        - category: architecture, key: api_pattern, value: REST
        - category: dependency, key: pydantic, value: >=2.0.0
    """

    class Category(models.TextChoices):
        TECH_STACK = "tech_stack", "Tech Stack"
        ARCHITECTURE = "architecture", "Architecture"
        FILE_STRUCTURE = "file_structure", "File Structure"
        API_DESIGN = "api_design", "API Design"
        COMPONENT = "component", "Component"
        CONSTRAINT = "constraint", "Constraint"
        DEPENDENCY = "dependency", "Dependency"
        TOOLING = "tooling", "Tooling"

    # Tenant isolation through project
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="decisions",
        verbose_name="Project",
    )

    # Link to execution round where decision was made
    execution_round = models.ForeignKey(
        'execution.ExecutionRound',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decisions",
        verbose_name="Execution round",
    )

    # Decision data
    category = models.CharField(
        max_length=50,
        choices=Category.choices,
        verbose_name="Decision category",
    )
    key = models.CharField(
        max_length=200,
        verbose_name="Decision key (e.g., frontend_framework, linter)",
    )
    value = models.TextField(
        verbose_name="Decision value (e.g., Vue 3, ESLint)",
    )
    description = models.TextField(
        blank=True,
        verbose_name="Human-readable explanation/rationale",
    )

    # Who made the decision
    made_by_agent = models.ForeignKey(
        Agent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decisions_made",
        verbose_name="Agent that made this decision",
    )
    made_by_agent_name = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Agent name (preserved even if agent deleted)",
    )

    # Round tracking
    round_index = models.IntegerField(
        default=0,
        verbose_name="Round index when decision was made",
    )

    # Metadata
    is_active = models.BooleanField(
        default=True,
        verbose_name="Is this decision still active",
    )
    superseded_by = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="supersedes",
        verbose_name="Newer decision that replaced this one",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Project Decision"
        verbose_name_plural = "Project Decisions"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["project", "category"]),
            models.Index(fields=["project", "category", "key"]),
            models.Index(fields=["execution_round"]),
        ]
        # Same category+key in a project should be unique for active decisions
        constraints = [
            models.UniqueConstraint(
                fields=["project", "category", "key"],
                condition=models.Q(is_active=True),
                name="unique_active_decision_per_project",
            )
        ]

    def __str__(self):
        return f"{self.category}:{self.key} = {self.value[:50]}"

    def save(self, *args, **kwargs):
        # Preserve agent name if agent is set
        if self.made_by_agent and not self.made_by_agent_name:
            self.made_by_agent_name = self.made_by_agent.name
        super().save(*args, **kwargs)

    def supersede(self, new_decision: 'ProjectDecision') -> None:
        """Mark this decision as superseded by a newer one."""
        self.is_active = False
        self.superseded_by = new_decision
        self.save(update_fields=["is_active", "superseded_by", "updated_at"])


class ProjectFileRegistry(models.Model):
    """Registry of files created in a project.

    Tracks the purpose and description of each file in the project
    workspace. Corresponds to AgentScope's ProjectMemory.register_file().
    """

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="file_registry",
        verbose_name="Project",
    )
    execution_round = models.ForeignKey(
        'execution.ExecutionRound',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="registered_files",
        verbose_name="Execution round",
    )

    file_path = models.CharField(
        max_length=500,
        verbose_name="Relative file path from workspace root",
    )
    description = models.TextField(
        verbose_name="Brief description of the file's purpose",
    )

    # Who created/registered the file
    created_by_agent = models.ForeignKey(
        Agent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="registered_files",
        verbose_name="Agent that created this file",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Project File Registry"
        verbose_name_plural = "Project File Registries"
        ordering = ["file_path"]
        unique_together = ["project", "file_path"]

    def __str__(self):
        return f"{self.file_path}: {self.description[:50]}"


class UserAssistant(models.Model):
    """User's personal AA (Assistant Agent) instance.

    Each user has exactly one AA that persists across all projects.
    The AA has its own memory (conversation history) and knowledge base,
    isolated from other users.

    Knowledge collection naming convention: ua_{tenant_id}_{user_id}
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='assistant',
        verbose_name="Owner user",
    )

    # AA configuration
    name = models.CharField(
        max_length=100,
        default='My Assistant',
        verbose_name="Assistant name",
    )
    system_prompt = models.TextField(
        blank=True,
        verbose_name="Custom system prompt",
        help_text="Custom instructions for the AA behavior",
    )
    preferences = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="User preferences",
        help_text="User-specific preferences (language, style, etc.)",
    )

    # Knowledge base
    knowledge_collection = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Knowledge collection name",
        help_text="Collection name in pgvector for user's personal knowledge",
    )
    knowledge_initialized = models.BooleanField(
        default=False,
        verbose_name="Knowledge base initialized",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "User Assistant"
        verbose_name_plural = "User Assistants"

    def __str__(self):
        return f"{self.name} (User: {self.user_id})"

    def get_knowledge_collection_name(self) -> str:
        """Generate or return the knowledge collection name.

        Format: ua_{tenant_id}_{user_id}
        """
        if self.knowledge_collection:
            return self.knowledge_collection

        # Get tenant_id from user's tenant profile
        tenant_id = "default"
        if hasattr(self.user, 'tenant_profile') and self.user.tenant_profile:
            tenant_id = str(self.user.tenant_profile.tenant_id)

        return f"ua_{tenant_id}_{self.user_id}"


class AssistantMemoryEntry(models.Model):
    """AA conversation memory entry.

    Stores conversation history and extracted facts for the user's AA.
    Supports different entry types:
    - conversation: Raw conversation messages
    - summary: Summarized conversation segments
    - fact: Extracted user facts/preferences
    """

    class EntryType(models.TextChoices):
        CONVERSATION = 'conversation', 'Conversation Message'
        SUMMARY = 'summary', 'Conversation Summary'
        FACT = 'fact', 'Extracted Fact'

    user_assistant = models.ForeignKey(
        UserAssistant,
        on_delete=models.CASCADE,
        related_name='memory_entries',
        verbose_name="User Assistant",
    )
    session_id = models.CharField(
        max_length=100,
        blank=True,
        db_index=True,
        verbose_name="Session ID",
        help_text="Groups messages by conversation session",
    )
    entry_type = models.CharField(
        max_length=20,
        choices=EntryType.choices,
        default=EntryType.CONVERSATION,
        verbose_name="Entry type",
    )
    role = models.CharField(
        max_length=20,
        verbose_name="Message role",
        help_text="user, assistant, or system",
    )
    content = models.TextField(
        verbose_name="Message content",
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assistant_memory_entries',
        verbose_name="Related project",
        help_text="Project context where this message occurred",
    )
    metadata = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Additional metadata",
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Assistant Memory Entry"
        verbose_name_plural = "Assistant Memory Entries"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["user_assistant", "session_id"]),
            models.Index(fields=["user_assistant", "entry_type"]),
        ]

    def __str__(self):
        return f"{self.role}: {self.content[:50]}..."


class DesignSession(models.Model):
    """Design session model for Pencil prototype generation.

    Tracks the design state for a conversation, supporting:
    - Streaming generation from LLM
    - Multi-round editing (modify, add, delete elements)
    - Persistent storage and EPGZ file generation

    Example design state:
    {
        "pages": [{"id": "p1", "name": "登录页", "width": 1440, "height": 900}],
        "elements": {
            "e1": {"type": "rect", "pageId": "p1", "x": 100, "y": 100, ...}
        }
    }
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        GENERATING = "generating", "Generating"
        BACKGROUND = "background", "Background"
        STOPPED = "stopped", "Stopped"
        COMPLETED = "completed", "Completed"
        ARCHIVED = "archived", "Archived"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Core relationships
    conversation = models.OneToOneField(
        Conversation,
        on_delete=models.CASCADE,
        related_name="design_session",
        verbose_name="Associated conversation",
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="design_sessions",
        verbose_name="Project",
    )
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='design_sessions',
        verbose_name="Tenant",
    )

    # Design state (JSON)
    current_state = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Current design state",
        help_text="JSON containing pages and elements",
    )
    version = models.IntegerField(
        default=1,
        verbose_name="State version",
        help_text="Incremented on each state update",
    )

    # Generated file
    epgz_s3_key = models.CharField(
        max_length=500,
        blank=True,
        verbose_name="EPGZ S3 key",
        help_text="S3 object key for the generated .epgz file",
    )
    epgz_size = models.IntegerField(
        default=0,
        verbose_name="EPGZ file size in bytes",
    )
    epgz_url = models.URLField(
        blank=True,
        verbose_name="EPGZ presigned URL",
        help_text="Presigned URL for downloading the .epgz file",
    )

    # EPGZ file cache for hierarchical context extraction
    pen_file_path = models.CharField(
        max_length=500,
        blank=True,
        null=True,
        verbose_name="EPGZ cache path",
        help_text="Local cache path for EPGZ file (used for hierarchical context in modify)",
    )

    # Celery task tracking
    celery_task_id = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="Celery task ID",
        help_text="ID of the active Celery task generating this design",
    )

    # Status tracking
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        verbose_name="Session status",
    )
    is_streaming = models.BooleanField(
        default=False,
        verbose_name="Is currently streaming",
        help_text="True while LLM is generating design",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Design Session"
        verbose_name_plural = "Design Sessions"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["project", "status"]),
            models.Index(fields=["tenant", "status"]),
        ]

    def __str__(self):
        return f"DesignSession {self.id} (v{self.version})"

    def get_state_summary(self) -> dict:
        """Get a summary of the current design state.

        Returns:
            dict: Summary with page count and element count.
        """
        pages = self.current_state.get("pages", [])
        elements = self.current_state.get("elements", {})
        return {
            "page_count": len(pages),
            "element_count": len(elements),
            "pages": [{"id": p.get("id"), "name": p.get("name")} for p in pages],
        }

    def increment_version(self) -> int:
        """Increment and return the new version number.

        Returns:
            int: The new version number.
        """
        self.version += 1
        self.save(update_fields=["version", "updated_at"])
        return self.version


class Ticket(models.Model):
    """User feedback ticket.

    Stores user-submitted feedback with optional screenshot uploaded to S3.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        UPLOADED = "uploaded", "Uploaded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='tickets',
    )
    description = models.TextField(blank=True)
    s3_key = models.CharField(max_length=500, blank=True)
    file_url = models.URLField(blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Ticket"
        verbose_name_plural = "Tickets"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Ticket {self.id} ({self.status})"


class Notification(models.Model):
    """User notification model.

    Supports both targeted (per-user) and broadcast notifications.
    Broadcast notifications create individual records for each user.

    Args:
        id (`uuid.UUID`):
            UUID primary key.
        recipient (`User`):
            Target user.
        tenant (`Tenant`):
            Tenant scope (optional).
        notification_type (`str`):
            Category: system, execution, payment, announcement.
        title (`str`):
            Short notification title.
        content (`str`):
            Notification body text.
        link (`str`):
            Optional frontend route to navigate on click.
        is_read (`bool`):
            Whether the user has read this notification.
        read_at (`datetime`):
            Timestamp when marked as read.
        metadata (`dict`):
            Extra JSON data (e.g. execution_round_id, project_id).
        created_by (`User`):
            Admin user who sent it (optional).
        created_at (`datetime`):
            Auto-generated creation timestamp.
    """

    class NotificationType(models.TextChoices):
        SYSTEM = "system", "System"
        EXECUTION = "execution", "Execution"
        PAYMENT = "payment", "Payment"
        ANNOUNCEMENT = "announcement", "Announcement"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        verbose_name="Recipient user",
    )
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="notifications",
        verbose_name="Tenant scope",
    )
    notification_type = models.CharField(
        max_length=20,
        choices=NotificationType.choices,
        default=NotificationType.SYSTEM,
        verbose_name="Notification type",
    )
    title = models.CharField(max_length=200, verbose_name="Title")
    content = models.TextField(blank=True, verbose_name="Content body")
    link = models.CharField(
        max_length=500, blank=True,
        verbose_name="Frontend route to navigate",
    )
    is_read = models.BooleanField(default=False, verbose_name="Is read")
    read_at = models.DateTimeField(null=True, blank=True, verbose_name="Read at")
    metadata = models.JSONField(default=dict, blank=True, verbose_name="Extra data")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_notifications",
        verbose_name="Created by (admin)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Notification"
        verbose_name_plural = "Notifications"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["recipient", "-created_at"]),
            models.Index(fields=["recipient", "is_read"]),
        ]

    def __str__(self):
        return f"{self.notification_type}: {self.title}"


class LLMProfile(models.Model):
    """Reusable LLM platform connection bundle.

    Holds the bits that multiple ``LLMConfig`` rows commonly share —
    provider / base_url / api_key / auth_token / default_model_id —
    so changing a key or upgrading the default model only requires
    editing one row, not each call site.

    A ``LLMConfig`` row may bind to a ``LLMProfile`` via ``profile`` FK.
    Resolution rules (see ``agentscope.scripts._llm_config._load_db_config``):

    * ``base_url`` / ``api_key`` / ``auth_token`` / ``provider`` come
      from the profile; ``LLMConfig`` may override any non-empty field.
    * ``model_id`` comes from ``LLMConfig.model_id``; falls back to
      ``profile.default_model_id`` when the LLMConfig field is blank.
    * ``extra`` is profile.extra merged shallowly with LLMConfig.extra
      (LLMConfig wins on key collision).

    Add new platforms by creating a profile with the appropriate
    ``provider`` value (used by the existing ``if provider == ...``
    branches in chat_service / suggest_agents / etc.).
    """

    name = models.CharField(
        max_length=64, unique=True,
        help_text="Display name, e.g. 'dashscope-qwen' or 'siliconflow'",
    )
    provider = models.CharField(
        max_length=32,
        help_text=(
            "dashscope / anthropic / openai / openai_compatible / "
            "siliconflow / minimax / zhipu / minimax-image"
        ),
    )
    base_url = models.URLField(max_length=512)
    api_key_encrypted = models.BinaryField(blank=True, default=b"")
    auth_token_encrypted = models.BinaryField(blank=True, default=b"")
    default_model_id = models.CharField(
        max_length=128, blank=True, default="",
        help_text="Used when an LLMConfig row leaves model_id blank.",
    )
    extra = models.JSONField(default=dict, blank=True)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "LLM Profile"
        verbose_name_plural = "LLM Profiles"

    def __str__(self):
        return f"{self.name} ({self.provider})"


class LLMConfig(models.Model):
    """Per-purpose LLM provider configuration, DB-backed.

    Each row is consumed by a single call site through
    ``agentscope.scripts._llm_config`` helpers. Switching model/provider/
    api_key updates take effect within ``_DB_TTL`` seconds in backend
    processes; ECI containers pick up new values at next round launch
    (already-running rounds keep their boot-time env). The
    ``api_key_encrypted`` and ``auth_token_encrypted`` fields hold
    Fernet-encrypted bytes; decode via ``api._llm_secrets.decrypt``.

    May bind to a ``LLMProfile`` to inherit base_url / api_key /
    auth_token / provider; per-row fields override the profile when
    non-empty. ``model_id`` falls back to ``profile.default_model_id``
    when blank.
    """

    PURPOSE_CHOICES = [
        ("chat", "主页 Chat"),
        ("suggest_agents", "Agent 推荐"),
        ("delivery_analyzer", "验收交付分析"),
        ("coupling_estimator", "耦合度估算"),
        ("acceptance_scoring", "验收打分"),
        ("agent_embedding", "Agent Embedding"),
        ("image_generation", "图片生成"),
        ("sandbox_claude_code", "Sandbox Claude Code"),
        ("container_agent", "Container Agent (override sandbox model)"),
    ]

    purpose = models.CharField(
        max_length=64, unique=True, choices=PURPOSE_CHOICES,
    )
    profile = models.ForeignKey(
        LLMProfile,
        null=True, blank=True,
        on_delete=models.PROTECT,
        related_name="configs",
        help_text="When set, base_url / api_key / auth_token / provider "
                  "default to the profile.",
    )
    provider = models.CharField(
        max_length=32, blank=True, default="",
        help_text=(
            "Override for profile.provider; leave blank to inherit. "
            "Supported: dashscope / anthropic / openai / openai_compatible "
            "/ siliconflow / minimax / zhipu"
        ),
    )
    base_url = models.URLField(max_length=512, blank=True, default="")
    model_id = models.CharField(max_length=128, blank=True, default="")
    api_key_encrypted = models.BinaryField(blank=True, default=b"")
    auth_token_encrypted = models.BinaryField(blank=True, default=b"")
    extra = models.JSONField(
        default=dict,
        blank=True,
        help_text="Misc params (max_concurrent, scheduler_prefix, etc.)",
    )
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["purpose"]
        verbose_name = "LLM Config"
        verbose_name_plural = "LLM Configs"

    def __str__(self):
        marker = "" if self.is_active else " [inactive]"
        return f"{self.purpose} ({self.provider}/{self.model_id}){marker}"


from django.db.models.signals import post_delete, post_save  # noqa: E402
from django.dispatch import receiver  # noqa: E402


@receiver(post_save, sender=LLMConfig)
@receiver(post_delete, sender=LLMConfig)
def _invalidate_llm_config_cache(sender, instance, **kwargs):
    try:
        from agentscope.scripts._llm_config import invalidate_db_cache

        invalidate_db_cache(instance.purpose)
    except Exception:
        pass


@receiver(post_save, sender=LLMProfile)
@receiver(post_delete, sender=LLMProfile)
def _invalidate_llm_profile_cache(sender, instance, **kwargs):
    """Profile changes affect every LLMConfig that binds to it; flush all."""
    try:
        from agentscope.scripts._llm_config import invalidate_db_cache

        invalidate_db_cache()
    except Exception:
        pass
