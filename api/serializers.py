"""
HiveCore API Serializers

Serializers for converting model instances to JSON and vice versa.
"""

from rest_framework import serializers

from .models import (
    Agent,
    AgentCollaboration,
    AgentTaskItem,
    AgentThinking,
    AssistantMemoryEntry,
    Conversation,
    DeliveryStandard,
    DesignSession,
    File,
    Folder,
    Message,
    MessageAttachment,
    Notification,
    Project,
    ProjectDecision,
    ProjectFileRegistry,
    Requirement,
    Task,
    TeamMember,
    Ticket,
    UserAssistant,
)


class AgentSerializer(serializers.ModelSerializer):
    """Serializer for Agent model."""

    class Meta:
        model = Agent
        fields = [
            "id",
            "name",
            "agent_no",
            "duty",
            "detail",
            "preview",
            "avatar",
            "cost_per_min",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class AgentListSerializer(serializers.ModelSerializer):
    """Simplified serializer for Agent list view."""

    class Meta:
        model = Agent
        fields = ["id", "name", "agent_no", "duty", "avatar", "cost_per_min"]


class MessageSerializer(serializers.ModelSerializer):
    """Serializer for Message model."""

    class Meta:
        model = Message
        fields = ["id", "type", "content", "tool_use_id", "tool_use_input", "created_at"]
        read_only_fields = ["id", "created_at"]


class DeliveryStandardSerializer(serializers.ModelSerializer):
    """Serializer for DeliveryStandard model."""

    class Meta:
        model = DeliveryStandard
        fields = ["id", "content", "order"]
        read_only_fields = ["id"]


class RequirementSerializer(serializers.ModelSerializer):
    """Serializer for Requirement model with nested delivery standards."""

    delivery_standards = DeliveryStandardSerializer(many=True, read_only=True)

    class Meta:
        model = Requirement
        fields = [
            "id", "content", "type", "status", "role",
            "is_implicit", "reason",
            "cancelled_at", "cancelled_reason",
            "delivery_standards", "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class RequirementCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating Requirement with delivery standards."""

    delivery_standards = serializers.ListField(
        child=serializers.CharField(), required=False, write_only=True
    )

    class Meta:
        model = Requirement
        fields = ["id", "content", "type", "delivery_standards", "conversation"]

    def create(self, validated_data):
        delivery_standards_data = validated_data.pop("delivery_standards", [])
        requirement = Requirement.objects.create(**validated_data)
        for idx, standard in enumerate(delivery_standards_data):
            DeliveryStandard.objects.create(
                requirement=requirement, content=standard, order=idx
            )
        return requirement


class ConversationSerializer(serializers.ModelSerializer):
    """Serializer for Conversation with nested messages and requirements."""

    messages = MessageSerializer(many=True, read_only=True)
    requirements = RequirementSerializer(many=True, read_only=True)
    linked_project_id = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id",
            "project",
            "linked_project_id",
            "title",
            "source_type",
            "first_user_message",
            "messages",
            "requirements",
            "completeness_assessment",
            "coupling_assessment",
            "is_pinned",
            "pinned_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
            "completeness_assessment",
            "coupling_assessment",
            "linked_project_id",
        ]

    def get_linked_project_id(self, obj):
        # Front-end uses this to skip POST /projects/ when the conversation
        # is already bound to a project. Two paths can bind: Conversation.project
        # (ForeignKey, many-to-one) and Project.main_conversation (OneToOne,
        # the chat-stream auto-create path uses only this one, leaving the
        # ForeignKey null), so we look at both.
        if obj.project_id:
            return obj.project_id
        try:
            return obj.as_main_project.id
        except Project.DoesNotExist:
            return None


class ConversationListSerializer(serializers.ModelSerializer):
    """Simplified serializer for Conversation list view."""

    message_count = serializers.SerializerMethodField()
    linked_project_id = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id",
            "project",
            "linked_project_id",
            "title",
            "source_type",
            "first_user_message",
            "completeness_assessment",
            "message_count",
            "is_pinned",
            "pinned_at",
            "created_at",
        ]

    def get_message_count(self, obj):
        return obj.messages.count()

    def get_linked_project_id(self, obj):
        if obj.project_id:
            return obj.project_id
        try:
            return obj.as_main_project.id
        except Project.DoesNotExist:
            return None


class TeamMemberSerializer(serializers.ModelSerializer):
    """Serializer for TeamMember model.

    Persona-as-subagent Phase 5+: the legacy nested ``agent`` block is
    synthesized from TeamMember flat fields when the Agent FK is null
    (the new default since confirm_team stopped creating Agent rows).
    Consumers that still read ``member.agent.agent_no`` / ``.name`` /
    ``.duty`` (e.g. bundled container_orchestrator's profile builder
    in older bundles) keep working without a code change. Frontend
    + new backend code should read the flat fields directly.
    """

    agent = serializers.SerializerMethodField()
    agent_id = serializers.PrimaryKeyRelatedField(
        queryset=Agent.objects.all(), source="agent", write_only=True,
        required=False, allow_null=True,
    )

    def get_agent(self, obj):
        """Emit a nested agent block. Synthesized from flat fields when
        the FK is null so legacy consumers keep working."""
        if obj.agent_id is not None and obj.agent is not None:
            return AgentListSerializer(obj.agent).data
        # Phase 5: FK is null → build a synthetic block from flat fields.
        return {
            "id": None,
            "name": obj.agent_name or obj.role or "",
            "agent_no": obj.agent_no or "",
            "duty": obj.duty or "",
            "avatar": "",
            "cost_per_min": "0.00",
        }
    project_id = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.all(), source="project", write_only=True
    )

    class Meta:
        model = TeamMember
        fields = [
            "id",
            "project_id",
            "agent",
            "agent_id",
            "role",
            "persona",
            "status",
            "time_spent",
            "cost",
            "progress",
            "progress_total",
            "joined_at",
            # Phase 1 flat fields (shadow-write of the Agent FK)
            "agent_no",
            "agent_name",
            "duty",
            "template",
        ]
        read_only_fields = ["id", "joined_at"]


class TaskSerializer(serializers.ModelSerializer):
    """Serializer for Task model."""

    agent = AgentListSerializer(read_only=True)
    agent_id = serializers.PrimaryKeyRelatedField(
        queryset=Agent.objects.all(),
        source="agent",
        write_only=True,
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Task
        fields = [
            "id",
            "title",
            "status",
            "agent",
            "agent_id",
            "time_spent",
            "cost",
            "progress",
            "progress_total",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class ProjectSerializer(serializers.ModelSerializer):
    """Serializer for Project model with nested data."""

    team_members = TeamMemberSerializer(many=True, read_only=True)
    member_count = serializers.SerializerMethodField()

    class Meta:
        model = Project
        fields = [
            "id",
            "name",
            "description",
            "status",
            "phase",
            "main_conversation",
            "artifact_type",
            "deployment_topology",
            "member_count",
            "run_time",
            "credits_usage",
            "total_cost",
            "progress",
            "latest_execution_round_id",
            "execution_snapshot",
            "team_members",
            "team_plan",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_member_count(self, obj):
        """Dynamically calculate team member count."""
        return obj.team_members.count()


class ProjectListSerializer(serializers.ModelSerializer):
    """Simplified serializer for Project list view."""

    member_count = serializers.SerializerMethodField()

    class Meta:
        model = Project
        fields = [
            "id",
            "name",
            "status",
            "phase",
            "main_conversation",
            "member_count",
            "progress",
            "total_cost",
            "latest_execution_round_id",
            "execution_snapshot",
            "created_at",
        ]

    def get_member_count(self, obj):
        """Dynamically calculate team member count."""
        return obj.team_members.count()


class ProjectStatsSerializer(serializers.Serializer):
    """Serializer for project statistics."""

    member_count = serializers.IntegerField()
    run_time = serializers.CharField()
    credits_usage = serializers.IntegerField()
    total_cost = serializers.DecimalField(max_digits=10, decimal_places=6)
    progress = serializers.IntegerField()
    progress_total = serializers.IntegerField()


# ============ Agent Detail Panel Serializers ============


class AgentThinkingSerializer(serializers.ModelSerializer):
    """Serializer for AgentThinking model."""

    class Meta:
        model = AgentThinking
        fields = ["id", "agent", "project", "content", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]


class AgentTaskItemSerializer(serializers.ModelSerializer):
    """Serializer for AgentTaskItem model."""

    agent_detail = AgentListSerializer(source="agent", read_only=True)

    class Meta:
        model = AgentTaskItem
        fields = [
            "id",
            "agent",
            "agent_detail",
            "agent_no",
            "task_uid",
            "project",
            "category",
            "content",
            "is_checked",
            "status",
            "progress",
            "duration_minutes",
            "started_at",
            "completed_at",
            "order",
            "inner_round_number",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class AgentCollaborationSerializer(serializers.ModelSerializer):
    """Serializer for AgentCollaboration model."""

    from_agent_detail = AgentListSerializer(source="from_agent", read_only=True)
    to_agent_detail = AgentListSerializer(source="to_agent", read_only=True)

    class Meta:
        model = AgentCollaboration
        fields = [
            "id",
            "agent",
            "agent_no",
            "project",
            "direction",
            "from_agent",
            "from_agent_detail",
            "to_agent",
            "to_agent_detail",
            "title",
            "content",
            "inner_round_number",
            "tag",
            "phase",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class AgentDetailPanelSerializer(serializers.Serializer):
    """Serializer for the complete agent detail panel data."""

    agent = AgentSerializer()
    thinking = AgentThinkingSerializer(allow_null=True)
    task_items = AgentTaskItemSerializer(many=True)
    collaborations = AgentCollaborationSerializer(many=True)


# ============ File Management Serializers ============


class FileSerializer(serializers.ModelSerializer):
    """Serializer for File model."""

    path = serializers.SerializerMethodField()

    class Meta:
        model = File
        fields = [
            "id",
            "project",
            "folder",
            "name",
            "source",
            "file_type",
            "size",
            "mime_type",
            "url",
            "s3_key",
            "thumbnail_url",
            "description",
            "content_status",
            "path",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "s3_key", "content_status", "created_at", "updated_at"]

    def get_path(self, obj):
        return obj.get_path()


class TenantFileSerializer(serializers.ModelSerializer):
    """Serializer for tenant-level file listing with project name."""

    path = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()
    uploaded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = File
        fields = [
            "id",
            "project",
            "project_name",
            "folder",
            "name",
            "source",
            "file_type",
            "size",
            "mime_type",
            "url",
            "s3_key",
            "thumbnail_url",
            "content_status",
            "path",
            "uploaded_by",
            "uploaded_by_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_path(self, obj):
        return obj.get_path()

    def get_project_name(self, obj):
        return obj.project.name if obj.project else None

    def get_uploaded_by_name(self, obj):
        return obj.uploaded_by.username if obj.uploaded_by else None


class ExecutionArtifactFileSerializer(serializers.Serializer):
    """Serializer that presents ExecutionArtifact as a unified file item."""

    id = serializers.UUIDField()
    name = serializers.CharField(source="file_name")
    file_path = serializers.CharField()
    size = serializers.IntegerField(source="size_bytes")
    file_type = serializers.CharField(source="artifact_type")
    source = serializers.SerializerMethodField()
    s3_key = serializers.CharField()
    project_id = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()
    execution_round_id = serializers.UUIDField()
    generated_by = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

    def get_source(self, obj):
        return "execution"

    def get_project_id(self, obj):
        return obj.execution_round.project_id if obj.execution_round else None

    def get_project_name(self, obj):
        return obj.execution_round.project.name if obj.execution_round and obj.execution_round.project else None

    def get_generated_by(self, obj):
        return obj.generated_by_agent.name if obj.generated_by_agent else None


class DesignSessionFileSerializer(serializers.Serializer):
    """Serializer that presents DesignSession as a unified file item."""

    id = serializers.UUIDField()
    name = serializers.SerializerMethodField()
    size = serializers.IntegerField(source="epgz_size")
    file_type = serializers.SerializerMethodField()
    source = serializers.SerializerMethodField()
    s3_key = serializers.CharField(source="epgz_s3_key")
    url = serializers.URLField(source="epgz_url")
    project_id = serializers.IntegerField()
    project_name = serializers.SerializerMethodField()
    image_count = serializers.SerializerMethodField()
    image_total_size = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()

    def get_name(self, obj):
        return f"{obj.project.name} - Design.epgz" if obj.project else f"Design-{str(obj.id)[:8]}.epgz"

    def get_file_type(self, obj):
        return "design"

    def get_source(self, obj):
        return "design"

    def get_project_name(self, obj):
        return obj.project.name if obj.project else None

    def get_image_count(self, obj):
        state = obj.current_state or {}
        elements = state.get("elements", {})
        return sum(1 for e in elements.values() if e.get("imageUrl"))

    def get_image_total_size(self, obj):
        state = obj.current_state or {}
        elements = state.get("elements", {})
        return sum(e.get("imageSize", 0) for e in elements.values() if e.get("imageUrl"))


class FolderSerializer(serializers.ModelSerializer):
    """Serializer for Folder model."""

    path = serializers.SerializerMethodField()
    children = serializers.SerializerMethodField()
    files = FileSerializer(many=True, read_only=True)

    class Meta:
        model = Folder
        fields = [
            "id",
            "project",
            "name",
            "parent",
            "created_by",
            "path",
            "children",
            "files",
            "created_at",
        ]
        read_only_fields = ["id", "created_by", "created_at"]

    def get_path(self, obj):
        return obj.get_path()

    def get_children(self, obj):
        children = obj.children.all()
        return FolderSerializer(children, many=True).data


class FolderListSerializer(serializers.ModelSerializer):
    """Simplified serializer for Folder list view."""

    path = serializers.SerializerMethodField()
    file_count = serializers.SerializerMethodField()

    class Meta:
        model = Folder
        fields = ["id", "name", "parent", "created_by", "path", "file_count", "created_at"]

    def get_path(self, obj):
        return obj.get_path()

    def get_file_count(self, obj):
        return obj.files.count()


class ArtifactFileSerializer(serializers.Serializer):
    """Serializer for ExecutionArtifact files."""

    id = serializers.CharField()
    name = serializers.CharField()
    file_path = serializers.CharField()
    size_bytes = serializers.IntegerField()
    artifact_type = serializers.CharField(allow_blank=True)
    language = serializers.CharField(allow_blank=True)
    created_at = serializers.CharField(allow_null=True)
    updated_at = serializers.CharField(allow_null=True)
    change_type = serializers.CharField(allow_blank=True)
    additions = serializers.IntegerField()
    deletions = serializers.IntegerField()
    author_agent_name = serializers.CharField(allow_blank=True)


class ArtifactFolderSerializer(serializers.Serializer):
    """Serializer for artifact folders."""

    name = serializers.CharField()
    files = ArtifactFileSerializer(many=True)


class FileTreeSerializer(serializers.Serializer):
    """Serializer for the complete file tree.

    Combines data from File/Folder models and ExecutionArtifact model.
    """

    total_files = serializers.IntegerField()
    folders = FolderSerializer(many=True)
    root_files = FileSerializer(many=True)
    # ExecutionArtifact data
    artifact_folders = ArtifactFolderSerializer(many=True, required=False, default=[])
    artifact_files = ArtifactFileSerializer(many=True, required=False, default=[])
    artifact_count = serializers.IntegerField(required=False, default=0)


class ProjectDecisionSerializer(serializers.ModelSerializer):
    """Serializer for project decisions."""

    made_by_agent_name = serializers.CharField(read_only=True)
    execution_round_id = serializers.UUIDField(
        source='execution_round.id',
        read_only=True,
        allow_null=True,
    )

    class Meta:
        model = ProjectDecision
        fields = [
            'id',
            'project',
            'execution_round',
            'execution_round_id',
            'category',
            'key',
            'value',
            'description',
            'made_by_agent',
            'made_by_agent_name',
            'round_index',
            'is_active',
            'superseded_by',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at', 'made_by_agent_name']


class ProjectDecisionListSerializer(serializers.ModelSerializer):
    """Serializer for project decision list view."""

    class Meta:
        model = ProjectDecision
        fields = [
            'id',
            'category',
            'key',
            'value',
            'description',
            'made_by_agent_name',
            'round_index',
            'is_active',
            'created_at',
        ]


class ProjectDecisionCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating project decisions."""

    class Meta:
        model = ProjectDecision
        fields = [
            'project',
            'execution_round',
            'category',
            'key',
            'value',
            'description',
            'made_by_agent',
            'round_index',
        ]

    def create(self, validated_data):
        # Check if there's an existing active decision with same category+key
        project = validated_data['project']
        category = validated_data['category']
        key = validated_data['key']

        existing = models.ProjectDecision.objects.filter(
            project=project,
            category=category,
            key=key,
            is_active=True,
        ).first()

        # Create the new decision
        new_decision = super().create(validated_data)

        # Supersede the old one if exists
        if existing:
            existing.supersede(new_decision)

        return new_decision


class ProjectFileRegistrySerializer(serializers.ModelSerializer):
    """Serializer for project file registry."""

    created_by_agent_name = serializers.CharField(
        source='created_by_agent.name',
        read_only=True,
        allow_null=True,
    )

    class Meta:
        model = ProjectFileRegistry
        fields = [
            'id',
            'project',
            'execution_round',
            'file_path',
            'description',
            'created_by_agent',
            'created_by_agent_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at']


class ProjectContextSerializer(serializers.Serializer):
    """Serializer for complete project context (decisions + files).

    Returns data formatted for agent prompts.
    """

    decisions = ProjectDecisionListSerializer(many=True)
    file_registry = ProjectFileRegistrySerializer(many=True)
    context_for_prompt = serializers.CharField()


# ============ Chat Serializers ============


class MessageAttachmentSerializer(serializers.ModelSerializer):
    """Serializer for MessageAttachment model."""

    file_url = serializers.CharField(source='file.url', read_only=True)

    class Meta:
        model = MessageAttachment
        fields = [
            'id',
            'file',
            'filename',
            'file_type',
            'file_url',
            'summary',
            'text_content',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class MessageWithAttachmentsSerializer(serializers.ModelSerializer):
    """Serializer for Message model with attachments."""

    attachments = MessageAttachmentSerializer(many=True, read_only=True)

    class Meta:
        model = Message
        fields = ['id', 'type', 'content', 'attachments', 'created_at']
        read_only_fields = ['id', 'created_at']


class ChatRequestSerializer(serializers.Serializer):
    """Serializer for chat request with optional file attachments."""

    content = serializers.CharField(help_text="User message content")
    file_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        default=list,
        help_text="List of File IDs to attach to this message",
    )
    stream_id = serializers.CharField(
        required=False,
        default='',
        help_text="Client-generated stream ID for Centrifugo recovery",
    )
    selected_elements = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
        help_text="Design elements selected by user on the prototype preview",
    )


class ExtractedRequirementSerializer(serializers.Serializer):
    """Serializer for extracted requirement from chat."""

    content = serializers.CharField()
    type = serializers.ChoiceField(
        choices=[('requirement', 'Requirement'), ('delivery_standard', 'Delivery Standard')],
        default='requirement',
    )
    delivery_standards = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
    )


class ChatResponseSerializer(serializers.Serializer):
    """Serializer for chat response."""

    user_message = MessageWithAttachmentsSerializer(help_text="The user message that was created")
    assistant_message = MessageSerializer(help_text="The assistant's response")
    requirements_created = RequirementSerializer(many=True, help_text="Newly created requirements")
    requirements_updated = RequirementSerializer(many=True, help_text="Updated requirements")


# ============ User Assistant Serializers ============


class AssistantMemoryEntrySerializer(serializers.ModelSerializer):
    """Serializer for AssistantMemoryEntry model."""

    class Meta:
        model = AssistantMemoryEntry
        fields = [
            'id',
            'session_id',
            'entry_type',
            'role',
            'content',
            'project',
            'metadata',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class UserAssistantSerializer(serializers.ModelSerializer):
    """Serializer for UserAssistant model."""

    knowledge_collection_name = serializers.SerializerMethodField(
        help_text="Auto-generated knowledge collection name"
    )

    class Meta:
        model = UserAssistant
        fields = [
            'id',
            'name',
            'system_prompt',
            'preferences',
            'knowledge_collection',
            'knowledge_collection_name',
            'knowledge_initialized',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'knowledge_collection_name', 'created_at', 'updated_at']

    def get_knowledge_collection_name(self, obj):
        """Get the auto-generated knowledge collection name."""
        return obj.get_knowledge_collection_name()


class UserAssistantUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating UserAssistant."""

    class Meta:
        model = UserAssistant
        fields = ['name', 'system_prompt', 'preferences']


class AssistantMemoryListSerializer(serializers.Serializer):
    """Serializer for listing assistant memory entries."""

    total_count = serializers.IntegerField(help_text="Total number of entries")
    entries = AssistantMemoryEntrySerializer(many=True, help_text="Memory entries")


# ============ Design Session Serializers ============


class DesignSessionSerializer(serializers.ModelSerializer):
    """Serializer for DesignSession model."""

    state_summary = serializers.SerializerMethodField(
        help_text="Summary of the design state"
    )
    conversation_id = serializers.UUIDField(
        source='conversation.id',
        read_only=True,
    )

    class Meta:
        model = DesignSession
        fields = [
            'id',
            'conversation',
            'conversation_id',
            'project',
            'current_state',
            'version',
            'epgz_s3_key',
            'epgz_url',
            'status',
            'is_streaming',
            'state_summary',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'version',
            'epgz_s3_key',
            'epgz_url',
            'is_streaming',
            'state_summary',
            'created_at',
            'updated_at',
        ]

    def get_state_summary(self, obj):
        """Get summary of the design state.

        Args:
            obj: DesignSession instance.

        Returns:
            dict: Summary with page and element counts.
        """
        return obj.get_state_summary()


class DesignSessionListSerializer(serializers.ModelSerializer):
    """Simplified serializer for DesignSession list view."""

    state_summary = serializers.SerializerMethodField()

    class Meta:
        model = DesignSession
        fields = [
            'id',
            'conversation',
            'project',
            'version',
            'status',
            'is_streaming',
            'state_summary',
            'created_at',
            'updated_at',
        ]

    def get_state_summary(self, obj):
        """Get summary of the design state."""
        return obj.get_state_summary()


class DesignSessionCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating DesignSession."""

    class Meta:
        model = DesignSession
        fields = [
            'conversation',
            'project',
            'current_state',
        ]

    def create(self, validated_data):
        """Create design session with tenant from request."""
        request = self.context.get('request')
        if request and hasattr(request, 'tenant'):
            validated_data['tenant'] = request.tenant

        # Set default state if not provided
        if 'current_state' not in validated_data:
            validated_data['current_state'] = {"pages": [], "elements": {}}

        return super().create(validated_data)


class DesignOperationSerializer(serializers.Serializer):
    """Serializer for design operations."""

    event = serializers.ChoiceField(
        choices=['page_start', 'page_end', 'element', 'done'],
        help_text="Operation event type",
    )
    op = serializers.ChoiceField(
        choices=['add', 'update', 'delete'],
        required=False,
        help_text="Element operation type (for element events)",
    )
    page = serializers.JSONField(
        required=False,
        help_text="Page definition (for page_start events)",
    )
    pageId = serializers.CharField(
        required=False,
        help_text="Page ID (for page_end events)",
    )
    element = serializers.JSONField(
        required=False,
        help_text="Element definition (for add operations)",
    )
    elementId = serializers.CharField(
        required=False,
        help_text="Element ID (for update/delete operations)",
    )
    changes = serializers.JSONField(
        required=False,
        help_text="Element changes (for update operations)",
    )


# ============ Ticket Serializers ============


class TicketCreateSerializer(serializers.Serializer):
    """Serializer for creating a ticket and getting presigned URL."""

    description = serializers.CharField(required=False, default='', allow_blank=True)
    filename = serializers.CharField()
    content_type = serializers.CharField()
    metadata = serializers.JSONField(required=False, default=dict)


class TicketSerializer(serializers.ModelSerializer):
    """Serializer for Ticket model."""

    class Meta:
        model = Ticket
        fields = [
            'id',
            'description',
            's3_key',
            'file_url',
            'status',
            'metadata',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class NotificationSerializer(serializers.ModelSerializer):
    """Serializer for Notification model (user-facing).

    Exposes read-only notification data with PATCH support for is_read only.
    """

    class Meta:
        model = Notification
        fields = [
            'id', 'notification_type', 'title', 'content',
            'link', 'is_read', 'read_at', 'metadata', 'created_at',
        ]
        read_only_fields = [
            'id', 'notification_type', 'title', 'content',
            'link', 'metadata', 'created_at',
        ]
