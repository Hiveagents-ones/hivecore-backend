"""
HiveCore API Views

ViewSets and API views for the HiveCore system.
"""

from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from tenants.mixins import TenantQuerySetMixin, ProjectTenantQuerySetMixin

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
    Project,
    ProjectDecision,
    ProjectFileRegistry,
    Requirement,
    Task,
    TeamMember,
    Ticket,
    UserAssistant,
)
from .serializers import (
    AgentCollaborationSerializer,
    AgentDetailPanelSerializer,
    AgentListSerializer,
    AgentSerializer,
    AgentTaskItemSerializer,
    AgentThinkingSerializer,
    AssistantMemoryEntrySerializer,
    AssistantMemoryListSerializer,
    ChatRequestSerializer,
    ChatResponseSerializer,
    ConversationListSerializer,
    ConversationSerializer,
    DeliveryStandardSerializer,
    DesignOperationSerializer,
    DesignSessionCreateSerializer,
    DesignSessionListSerializer,
    DesignSessionSerializer,
    FileSerializer,
    FileTreeSerializer,
    FolderListSerializer,
    FolderSerializer,
    MessageSerializer,
    MessageWithAttachmentsSerializer,
    ProjectDecisionCreateSerializer,
    ProjectDecisionListSerializer,
    ProjectDecisionSerializer,
    ProjectFileRegistrySerializer,
    ProjectListSerializer,
    ProjectSerializer,
    ProjectStatsSerializer,
    RequirementCreateSerializer,
    RequirementSerializer,
    TaskSerializer,
    TeamMemberSerializer,
    TicketCreateSerializer,
    TicketSerializer,
    UserAssistantSerializer,
    UserAssistantUpdateSerializer,
)


@extend_schema_view(
    list=extend_schema(summary="List all agents", tags=["Agents"]),
    retrieve=extend_schema(summary="Get agent details", tags=["Agents"]),
    create=extend_schema(summary="Create a new agent", tags=["Agents"]),
    update=extend_schema(summary="Update an agent", tags=["Agents"]),
    partial_update=extend_schema(summary="Partially update an agent", tags=["Agents"]),
    destroy=extend_schema(summary="Delete an agent", tags=["Agents"]),
)
class AgentViewSet(viewsets.ModelViewSet):
    """ViewSet for Agent CRUD operations."""

    queryset = Agent.objects.all()

    def get_serializer_class(self):
        if self.action == "list":
            return AgentListSerializer
        return AgentSerializer


@extend_schema_view(
    list=extend_schema(summary="List all projects", tags=["Projects"]),
    retrieve=extend_schema(summary="Get project details", tags=["Projects"]),
    create=extend_schema(summary="Create a new project", tags=["Projects"]),
    update=extend_schema(summary="Update a project", tags=["Projects"]),
    partial_update=extend_schema(
        summary="Partially update a project", tags=["Projects"]
    ),
    destroy=extend_schema(summary="Delete a project", tags=["Projects"]),
)
class ProjectViewSet(TenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Project CRUD operations.

    Tenant-isolated: Users can only access projects belonging to their tenant.
    """

    queryset = Project.objects.all()

    def _copy_conversation_decisions(self, project):
        """Copy artifact_type, project_name, and deliverables from main conversation."""
        import logging

        conv = project.main_conversation
        if not conv or not conv.completeness_assessment:
            return
        assessment = conv.completeness_assessment
        update_fields = []

        artifact_type = assessment.get('artifact_type')
        if artifact_type and artifact_type in {'web', 'document', 'code', 'design'}:
            if not project.artifact_type:
                project.artifact_type = artifact_type
                update_fields.append('artifact_type')

        project_name = assessment.get('project_name')
        if project_name and (project.name.startswith('项目 ') or not project.name):
            project.name = project_name
            update_fields.append('name')

        deliverables = assessment.get('deliverables')
        if deliverables and not project.deliverables:
            project.deliverables = deliverables
            update_fields.append('deliverables')

        if update_fields:
            project.save(update_fields=update_fields)
            logging.getLogger(__name__).info(
                f"Project {project.id} copied from conversation: "
                f"artifact_type={artifact_type}, name={project_name}, "
                f"deliverables={len(deliverables) if deliverables else 0}"
            )

    def perform_create(self, serializer):
        """Create project with tenant and copy AA decisions."""
        super().perform_create(serializer)
        self._copy_conversation_decisions(serializer.instance)

    def perform_update(self, serializer):
        """Update project and copy AA decisions if main_conversation just set."""
        super().perform_update(serializer)
        project = serializer.instance
        if 'main_conversation' in serializer.validated_data:
            self._copy_conversation_decisions(project)

    def get_serializer_class(self):
        if self.action == "list":
            return ProjectListSerializer
        return ProjectSerializer

    @extend_schema(
        summary="Get project statistics",
        tags=["Projects"],
        responses={200: ProjectStatsSerializer},
    )
    @action(detail=True, methods=["get"])
    def stats(self, request, pk=None):
        """Get statistics for a specific project."""
        from django.db.models import Sum
        from execution.models import ExecutionProgress

        project = self.get_object()
        tasks = list(project.tasks.all())
        total_progress = sum(task.progress for task in tasks)
        total_progress_max = sum(task.progress_total for task in tasks) or 100
        latest_round = None

        if not tasks:
            latest_round = project.execution_rounds.order_by('-created_at').first()
            if latest_round:
                try:
                    progress = latest_round.progress
                except ExecutionProgress.DoesNotExist:
                    progress = None

                if progress:
                    total_progress = progress.progress_percent or 0
                    total_progress_max = 100

        run_time = project.run_time
        if not run_time:
            if latest_round is None:
                latest_round = project.execution_rounds.order_by('-created_at').first()
            if latest_round and latest_round.duration_seconds:
                duration_seconds = int(latest_round.duration_seconds)
                hours = duration_seconds // 3600
                minutes = (duration_seconds % 3600) // 60
                seconds = duration_seconds % 60
                run_time = f"{hours}h{minutes}m{seconds}s"

        # 从 UsageRecord 聚合 token 和 cost 数据（通过 observability 推送的实际使用数据）
        usage_stats = project.usage_records.aggregate(
            total_tokens=Sum('total_tokens'),
            total_cost=Sum('cost_usd'),
        )
        credits_usage = usage_stats.get('total_tokens') or project.credits_usage or 0
        total_cost = usage_stats.get('total_cost') or project.total_cost or 0

        stats = {
            "member_count": project.team_members.count(),
            "run_time": run_time or "0h",
            "credits_usage": credits_usage,
            "total_cost": float(total_cost),
            "progress": total_progress,
            "progress_total": total_progress_max,
        }
        serializer = ProjectStatsSerializer(stats)
        return Response(serializer.data)

    @extend_schema(
        summary="Get project tasks",
        tags=["Projects"],
        responses={200: TaskSerializer(many=True)},
    )
    @action(detail=True, methods=["get"])
    def tasks(self, request, pk=None):
        """Get all tasks for a specific project."""
        project = self.get_object()
        tasks = project.tasks.all()
        serializer = TaskSerializer(tasks, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Get project team members",
        tags=["Projects"],
        responses={200: TeamMemberSerializer(many=True)},
    )
    @action(detail=True, methods=["get"])
    def team(self, request, pk=None):
        """Get all team members for a specific project.

        Auto-initializes team from available agents if project has no members.
        """
        project = self.get_object()

        # Auto-initialize team if empty
        if not project.team_members.exists():
            self._init_team_members(project)

        members = project.team_members.all()
        serializer = TeamMemberSerializer(members, many=True)
        return Response(serializer.data)

    def _init_team_members(self, project):
        """Initialize team members from available agents."""
        agents = Agent.objects.all()[:6]
        for agent in agents:
            TeamMember.objects.create(
                project=project,
                agent=agent,
                role=agent.duty or agent.name,
                status='Await',
                time_spent='0mins',
                cost=0,
                progress=0,
                progress_total=100,
            )
        project.member_count = project.team_members.count()
        project.save(update_fields=['member_count'])

    @extend_schema(
        summary="Initialize project team with default agents",
        tags=["Projects"],
        responses={200: TeamMemberSerializer(many=True)},
    )
    @action(detail=True, methods=["post"])
    def init_team(self, request, pk=None):
        """Initialize team members for a project if not already present.

        This creates default team members from available agents.
        Useful for projects created before the auto-team feature.
        """
        project = self.get_object()

        # Check if project already has team members
        if project.team_members.exists():
            members = project.team_members.all()
            serializer = TeamMemberSerializer(members, many=True)
            return Response({
                "message": "Team already initialized",
                "members": serializer.data,
            })

        # Initialize team using helper method
        self._init_team_members(project)

        members = project.team_members.all()
        serializer = TeamMemberSerializer(members, many=True)
        return Response({
            "message": f"Team initialized with {members.count()} members",
            "members": serializer.data,
        }, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Confirm team with selected agents",
        description="""
        Confirm team members from suggest_agents results.

        This endpoint:
        1. Creates Agent records for Metaso agents (source_type='metaso')
        2. Creates TeamMember records linking agents to project
        3. Updates project phase to 'working'

        Request body:
        {
            "selections": [
                {
                    "selected_type": "metaso",  // or "library"
                    "metaso_agent": {...},      // from suggest_agents
                    "library_agent_id": 123     // DB Agent.id for library
                }
            ]
        }
        """,
        tags=["Projects"],
        responses={200: TeamMemberSerializer(many=True)},
    )
    @action(detail=True, methods=["post"], url_path="confirm-team")
    def confirm_team(self, request, pk=None):
        """Confirm team with selected agents from suggest_agents results.

        This creates Agent records (for Metaso type) and TeamMember associations.
        Knowledge bases are NOT built here - they are built lazily during execution.
        """
        import uuid
        from django.db import transaction

        project = self.get_object()
        selections = request.data.get("selections", [])

        if not selections:
            return Response(
                {"error": "No selections provided"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Get tenant from request (for Metaso agents)
        tenant = getattr(request, 'tenant', None)

        created_agents = []
        team_members = []

        with transaction.atomic():
            # Clear existing team members if re-confirming
            project.team_members.all().delete()

            for idx, selection in enumerate(selections):
                selected_type = selection.get("selected_type", "metaso")

                if selected_type == "metaso":
                    # Create new Metaso Agent record
                    metaso_spec = selection.get("metaso_agent", {})
                    if not metaso_spec:
                        continue

                    # Generate unique agent_no
                    agent_no = f"Agent-{project.id}-{idx + 1}-{uuid.uuid4().hex[:6]}"

                    # Extract fields from metaso_spec
                    runtime_id = metaso_spec.get("agent_id", f"metaso_{uuid.uuid4().hex[:8]}")
                    name = metaso_spec.get("name", "Metaso Agent")
                    description = metaso_spec.get("description", "")
                    tags = metaso_spec.get("tags", metaso_spec.get("skills", []))
                    domains = metaso_spec.get("domains", [])
                    system_prompt = metaso_spec.get("system_prompt", "")
                    search_query = metaso_spec.get("search_query", "")

                    # Extract MCP configs if provided
                    mcp_configs = metaso_spec.get("mcp_configs", [])

                    # Create Agent record (knowledge_initialized=False)
                    agent = Agent.objects.create(
                        name=name,
                        agent_no=agent_no,
                        duty=metaso_spec.get("role", description[:100] if description else name),
                        detail=description,
                        source_type=Agent.SourceType.METASO,
                        runtime_agent_id=runtime_id,
                        knowledge_collection=runtime_id.replace("-", "_"),
                        knowledge_initialized=False,  # Will be built during execution
                        profile_json={
                            "tags": tags,
                            "domains": domains,
                            "system_prompt": system_prompt,
                            "search_query": search_query,
                            "assigned_requirements": metaso_spec.get("assigned_requirements", []),
                            "priority": metaso_spec.get("priority", "medium"),
                            "mcp_configs": mcp_configs,  # MCP configs from suggest-agents
                        },
                        tags=tags,
                        domains=domains,
                        tenant=tenant,
                    )
                    created_agents.append(agent)

                elif selected_type == "library":
                    # Use existing library Agent
                    library_agent_id = selection.get("library_agent_id")
                    if not library_agent_id:
                        continue

                    try:
                        agent = Agent.objects.get(id=library_agent_id)
                    except Agent.DoesNotExist:
                        continue

                else:
                    continue

                # Create TeamMember association
                role = selection.get("role", agent.duty or agent.name)
                member = TeamMember.objects.create(
                    project=project,
                    agent=agent,
                    role=role,
                    status=TeamMember.MemberStatus.AWAIT,
                    time_spent="0mins",
                    cost=0,
                    progress=0,
                    progress_total=100,
                )
                team_members.append(member)

            # Update project
            project.phase = Project.Phase.WORKING
            project.member_count = len(team_members)
            project.save(update_fields=["phase", "member_count", "updated_at"])

        return Response({
            "message": f"Team confirmed with {len(team_members)} members ({len(created_agents)} new Metaso agents)",
            "team_members": TeamMemberSerializer(team_members, many=True).data,
            "created_agent_ids": [a.id for a in created_agents],
        }, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(summary="List all conversations", tags=["Conversations"]),
    retrieve=extend_schema(summary="Get conversation details", tags=["Conversations"]),
    create=extend_schema(summary="Create a new conversation", tags=["Conversations"]),
    update=extend_schema(summary="Update a conversation", tags=["Conversations"]),
    partial_update=extend_schema(
        summary="Partially update a conversation", tags=["Conversations"]
    ),
    destroy=extend_schema(summary="Delete a conversation", tags=["Conversations"]),
)
class ConversationViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Conversation CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = Conversation.objects.all()
    filterset_fields = ["project", "source_type"]

    def get_serializer_class(self):
        if self.action == "list":
            return ConversationListSerializer
        return ConversationSerializer

    def perform_create(self, serializer):
        """Create conversation and set as project's main_conversation if not already set."""
        conversation = serializer.save()
        project = conversation.project
        if project and not project.main_conversation_id:
            project.main_conversation = conversation
            project.save(update_fields=['main_conversation'])

    @extend_schema(
        summary="Get conversation by source type",
        tags=["Conversations"],
        responses={200: ConversationSerializer},
    )
    @action(detail=False, methods=["get"], url_path="by-source-type/(?P<source_type>[^/.]+)")
    def by_source_type(self, request, source_type=None):
        """Get the first conversation with the specified source type."""
        conversation = self.queryset.filter(source_type=source_type).first()
        if not conversation:
            return Response(
                {"error": f"No conversation found with source_type: {source_type}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = ConversationSerializer(conversation)
        return Response(serializer.data)

    @extend_schema(
        summary="Add a message to conversation",
        tags=["Conversations"],
        request=MessageSerializer,
        responses={201: MessageSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_message(self, request, pk=None):
        """Add a new message to the conversation."""
        conversation = self.get_object()
        serializer = MessageSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(conversation=conversation)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Add a requirement to conversation",
        tags=["Conversations"],
        request=RequirementCreateSerializer,
        responses={201: RequirementSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_requirement(self, request, pk=None):
        """Add a new requirement to the conversation."""
        conversation = self.get_object()
        serializer = RequirementCreateSerializer(data=request.data)
        if serializer.is_valid():
            requirement = serializer.save(conversation=conversation)
            return Response(
                RequirementSerializer(requirement).data, status=status.HTTP_201_CREATED
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Chat with AA assistant",
        description="""
        Send a message to the AA assistant and receive a response.

        The AA will:
        1. Process the user message
        2. Generate an intelligent response
        3. Extract requirements and delivery standards from the conversation
        4. Update the requirements list automatically

        Each call creates:
        - A user message (type='user')
        - An assistant message (type='assistant')
        - Optionally new requirements with delivery standards
        """,
        tags=["Conversations"],
        request=ChatRequestSerializer,
        responses={201: ChatResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def chat(self, request, pk=None):
        """Chat with AA assistant and update requirements.

        This endpoint:
        1. Saves the user message with optional file attachments
        2. Calls the AA to generate a response with file context
        3. Extracts requirements from the conversation
        4. Creates/updates requirement records
        5. Returns the response with updated requirements
        6. Saves messages to user's AA memory (DBAAMemoryStore)
        """
        from .chat_service import get_chat_service, FileAttachment as ServiceFileAttachment
        from .services import DBAAMemoryStore

        conversation = self.get_object()

        # Initialize AA memory store for the current user
        user_id = str(request.user.id)
        session_id = f"conv_{conversation.id}"
        project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
        memory_store = DBAAMemoryStore(session_id=session_id, project_id=project_id)

        # Validate request
        serializer = ChatRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user_content = serializer.validated_data['content']
        file_ids = serializer.validated_data.get('file_ids', [])

        # Get conversation history with tool_use data for proper API message reconstruction
        history = [
            {
                'type': msg.type,
                'content': msg.content,
                'tool_use_id': msg.tool_use_id,
                'tool_use_input': msg.tool_use_input,
            }
            for msg in conversation.messages.order_by('created_at')
        ]

        # Create user message
        user_message = Message.objects.create(
            conversation=conversation,
            type='user',
            content=user_content,
        )

        # Save user message to AA memory
        try:
            memory_store.append(user_id, 'user', user_content)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to save user message to AA memory: {e}")

        # Process file attachments
        attachments = []
        if file_ids:
            files = File.objects.filter(id__in=file_ids)
            for file in files:
                # If extraction is still processing, wait briefly
                if file.content_status == "processing":
                    import time
                    for _ in range(6):  # wait up to 6s
                        time.sleep(1)
                        file.refresh_from_db(fields=["content_status", "extracted_text", "content_summary"])
                        if file.content_status != "processing":
                            break

                # If still not ready (uploaded but task not started), extract synchronously
                if file.content_status in ("uploaded", "processing"):
                    try:
                        from api.tasks.file_processing import extract_file_content
                        extract_file_content.apply(args=[file.id])
                        file.refresh_from_db()
                    except Exception as e:
                        import logging
                        logging.getLogger(__name__).warning(
                            f"Sync file extraction failed for {file.id}: {e}"
                        )

                # Populate attachment from File's extracted content
                text_content = file.extracted_text or ""
                summary = file.content_summary or ""

                attachment = MessageAttachment.objects.create(
                    message=user_message,
                    file=file,
                    filename=file.name,
                    file_type=file.file_type,
                    text_content=text_content,
                    summary=summary,
                )

                # Create service attachment for LLM context
                attachments.append(ServiceFileAttachment(
                    id=file.id,
                    filename=file.name,
                    file_type=file.file_type,
                    content=text_content or None,
                    summary=summary or None,
                ))

        # Load AA memory from previous conversations for context
        aa_memory_context = None
        try:
            aa_memory_context = memory_store.get_memory_for_context(
                user_id,
                session_limit=10,
                exclude_session_id=session_id,
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to load AA memory context: {e}")

        # Get existing requirements for this conversation (include ID for incremental updates)
        existing_requirements = []
        for req in conversation.requirements.prefetch_related('delivery_standards').all():
            existing_requirements.append({
                'id': req.id,
                'content': req.content,
                'type': req.type,
                'delivery_standards': [ds.content for ds in req.delivery_standards.all()],
            })

        # Call AA chat service with attachments, memory context, and existing requirements
        chat_service = get_chat_service()
        try:
            chat_response = chat_service.chat_sync(
                history,
                user_content,
                attachments=attachments if attachments else None,
                aa_memory_context=aa_memory_context if aa_memory_context else None,
                existing_requirements=existing_requirements if existing_requirements else None,
            )
        except Exception as e:
            # Rollback user message on error
            user_message.delete()
            return Response(
                {'error': f'Chat service error: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Create assistant message
        assistant_message = Message.objects.create(
            conversation=conversation,
            type='assistant',
            content=chat_response.content,
        )

        # Save assistant message to AA memory
        try:
            memory_store.append(user_id, 'assistant', chat_response.content)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to save assistant message to AA memory: {e}")

        # Process extracted requirements - incremental update based on ID
        requirements_created = []
        requirements_updated = []
        returned_ids = set()

        if chat_response.requirements:
            for extracted in chat_response.requirements:
                if not extracted.content:
                    continue

                req_id = extracted.id  # 从 ExtractedRequirement 获取 ID

                if req_id:
                    # 更新已有需求
                    returned_ids.add(req_id)
                    try:
                        requirement = Requirement.objects.get(id=req_id, conversation=conversation)
                        requirement.content = extracted.content
                        requirement.type = extracted.type
                        requirement.save()
                        # 更新交付标准：先删除旧的，再创建新的
                        requirement.delivery_standards.all().delete()
                        for idx, ds_content in enumerate(extracted.delivery_standards):
                            DeliveryStandard.objects.create(
                                requirement=requirement,
                                content=ds_content,
                                order=idx,
                            )
                        requirements_updated.append(requirement)
                    except Requirement.DoesNotExist:
                        # ID 无效，当作新需求处理
                        req_id = None

                if not req_id:
                    # 新增需求
                    requirement = Requirement.objects.create(
                        conversation=conversation,
                        content=extracted.content,
                        type=extracted.type,
                    )
                    for idx, ds_content in enumerate(extracted.delivery_standards):
                        DeliveryStandard.objects.create(
                            requirement=requirement,
                            content=ds_content,
                            order=idx,
                        )
                    requirements_created.append(requirement)

        # 注意：不删除未返回的需求（防止丢失）
        # 如果需要支持删除，可以让 LLM 显式标记要删除的需求

        # Update project name if AI generated one
        project_name = chat_response.project_name
        if project_name and conversation.project:
            # Only update if current name is a temporary placeholder
            current_name = conversation.project.name
            if current_name.startswith('项目 ') or not current_name:
                conversation.project.name = project_name
                conversation.project.save(update_fields=['name'])
                import logging
                logging.getLogger(__name__).info(f"Updated project name to: {project_name}")

        # Update artifact_type if AA classified it
        if chat_response.artifact_type and conversation.project:
            valid_types = {'web', 'document', 'code', 'design'}
            if chat_response.artifact_type in valid_types:
                conversation.project.artifact_type = chat_response.artifact_type
                conversation.project.save(update_fields=['artifact_type', 'updated_at'])
                import logging
                logging.getLogger(__name__).info(f"Updated project artifact_type to: {chat_response.artifact_type}")

        # Save deliverables and other decisions to completeness_assessment
        deliverables = chat_response.deliverables
        assessment = conversation.completeness_assessment or {}
        if chat_response.artifact_type:
            assessment['artifact_type'] = chat_response.artifact_type
        if project_name:
            assessment['project_name'] = project_name
        if deliverables:
            assessment['deliverables'] = deliverables
        if assessment:
            conversation.completeness_assessment = assessment
            conversation.save(update_fields=['completeness_assessment', 'updated_at'])

        # Build response with attachments
        response_data = {
            'user_message': MessageWithAttachmentsSerializer(user_message).data,
            'assistant_message': MessageSerializer(assistant_message).data,
            'requirements_created': RequirementSerializer(requirements_created, many=True).data,
            'requirements_updated': RequirementSerializer(requirements_updated, many=True).data,
            'project_name': project_name,  # AI-generated project name
            'deliverables': deliverables,
        }

        return Response(response_data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Stream chat with AA assistant",
        description="""
        Stream chat response from AA assistant using Server-Sent Events (SSE).

        The response is streamed as a series of SSE events:
        - event: token - Contains a text chunk
        - event: done - Contains the final message and extracted requirements
        - event: error - Contains error information
        """,
        tags=["Conversations"],
        request=ChatRequestSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"], url_path="chat-stream")
    def chat_stream(self, request, pk=None):
        """Stream chat with AA assistant using SSE."""
        import json
        import logging
        from django.http import StreamingHttpResponse
        from .chat_service import get_chat_service, FileAttachment as ServiceFileAttachment
        from .services import DBAAMemoryStore

        conversation = self.get_object()

        # Initialize AA memory store for the current user
        user_id = str(request.user.id)
        session_id = f"conv_{conversation.id}"
        project_id = conversation.project_id if hasattr(conversation, 'project_id') else None
        memory_store = DBAAMemoryStore(session_id=session_id, project_id=project_id)

        # Validate request
        serializer = ChatRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user_content = serializer.validated_data['content']
        file_ids = serializer.validated_data.get('file_ids', [])
        stream_id = serializer.validated_data.get('stream_id', '')

        # Build Centrifugo channel for dual-write (if stream_id provided)
        centrifugo_channel = f"chat:{conversation.id}:{stream_id}" if stream_id else ''

        # Get conversation history with tool_use data for proper API message reconstruction
        history = [
            {
                'type': msg.type,
                'content': msg.content,
                'tool_use_id': msg.tool_use_id,
                'tool_use_input': msg.tool_use_input,
            }
            for msg in conversation.messages.order_by('created_at')
        ]

        # Create user message
        user_message = Message.objects.create(
            conversation=conversation,
            type='user',
            content=user_content,
        )

        # Save user message to AA memory
        try:
            memory_store.append(user_id, 'user', user_content)
        except Exception as e:
            logging.getLogger(__name__).warning(f"Failed to save user message to AA memory: {e}")

        # Process file attachments
        attachments = []
        if file_ids:
            files = File.objects.filter(id__in=file_ids)
            for file in files:
                # If extraction is still processing, wait briefly
                if file.content_status == "processing":
                    import time
                    for _ in range(6):
                        time.sleep(1)
                        file.refresh_from_db(fields=["content_status", "extracted_text", "content_summary"])
                        if file.content_status != "processing":
                            break

                # If still not ready, extract synchronously as fallback
                if file.content_status in ("uploaded", "processing"):
                    try:
                        from api.tasks.file_processing import extract_file_content
                        extract_file_content.apply(args=[file.id])
                        file.refresh_from_db()
                    except Exception as e:
                        logging.getLogger(__name__).warning(
                            f"Sync file extraction failed for {file.id}: {e}"
                        )

                text_content = file.extracted_text or ""
                summary = file.content_summary or ""

                attachment = MessageAttachment.objects.create(
                    message=user_message,
                    file=file,
                    filename=file.name,
                    file_type=file.file_type,
                    text_content=text_content,
                    summary=summary,
                )
                attachments.append(ServiceFileAttachment(
                    id=file.id,
                    filename=file.name,
                    file_type=file.file_type,
                    content=text_content or None,
                    summary=summary or None,
                ))

        # Load AA memory from previous conversations for context
        aa_memory_context = None
        try:
            aa_memory_context = memory_store.get_memory_for_context(
                user_id,
                session_limit=10,
                exclude_session_id=session_id,
            )
        except Exception as e:
            logging.getLogger(__name__).warning(f"Failed to load AA memory context: {e}")

        # Get existing requirements for this conversation (include ID for incremental updates)
        existing_requirements = []
        for req in conversation.requirements.prefetch_related('delivery_standards').all():
            existing_requirements.append({
                'id': req.id,
                'content': req.content,
                'type': req.type,
                'delivery_standards': [ds.content for ds in req.delivery_standards.all()],
            })

        def _cf_pub(event_type, data):
            """Best-effort dual-write to Centrifugo."""
            if not centrifugo_channel:
                return
            try:
                from observability.centrifugo import get_centrifugo_client
                client = get_centrifugo_client()
                if client:
                    client.publish(centrifugo_channel, {'type': event_type, **data})
            except Exception:
                pass

        def event_stream():
            chat_service = get_chat_service()
            full_content = ""
            requirements_data = []

            # Phase 1: 发送"准备上下文"状态
            status_data = {'phase': 'preparing', 'message': '正在准备上下文...'}
            _cf_pub('status', status_data)
            yield f"event: status\ndata: {json.dumps(status_data)}\n\n"

            # Phase 2: 发送"分析需求"状态（LLM 即将开始推理）
            status_data = {'phase': 'thinking', 'message': '正在分析需求...'}
            _cf_pub('status', status_data)
            yield f"event: status\ndata: {json.dumps(status_data)}\n\n"

            first_token_sent = False

            try:
                for event in chat_service.chat_stream(
                    history,
                    user_content,
                    attachments=attachments if attachments else None,
                    aa_memory_context=aa_memory_context if aa_memory_context else None,
                    existing_requirements=existing_requirements if existing_requirements else None,
                ):
                    if event['type'] == 'token':
                        if not first_token_sent:
                            first_token_sent = True
                            # Phase 3: 收到首个 token，切换到"生成回复"阶段
                            status_data = {'phase': 'streaming', 'message': '正在生成回复...'}
                            _cf_pub('status', status_data)
                            yield f"event: status\ndata: {json.dumps(status_data)}\n\n"
                        full_content += event['content']
                        data = {'content': event['content']}
                        _cf_pub('token', data)
                        yield f"event: token\ndata: {json.dumps(data)}\n\n"
                    elif event['type'] == 'requirement_start':
                        index = event.get('index', 0)
                        # Phase 4: 首次出现 requirement_start 时，切换到"提取需求"阶段
                        if index == 0:
                            status_data = {'phase': 'extracting', 'message': '正在提取需求列表...'}
                            _cf_pub('status', status_data)
                            yield f"event: status\ndata: {json.dumps(status_data)}\n\n"
                        data = {'index': index}
                        _cf_pub('requirement_start', data)
                        yield f"event: requirement_start\ndata: {json.dumps(data)}\n\n"
                    elif event['type'] == 'requirement_token':
                        content = event.get('content', '')
                        index = event.get('index', 0)
                        data = {'content': content, 'index': index}
                        _cf_pub('requirement_token', data)
                        yield f"event: requirement_token\ndata: {json.dumps(data)}\n\n"
                    elif event['type'] == 'requirement_end':
                        index = event.get('index', 0)
                        data = {'index': index}
                        _cf_pub('requirement_end', data)
                        yield f"event: requirement_end\ndata: {json.dumps(data)}\n\n"
                    elif event['type'] == 'requirement':
                        requirement = event.get('requirement', {})
                        index = event.get('index', 0)
                        data = {'requirement': requirement, 'index': index}
                        _cf_pub('requirement', data)
                        yield f"event: requirement\ndata: {json.dumps(data)}\n\n"
                    elif event['type'] == 'requirements':
                        requirements_data = event.get('requirements', [])
                        data = {'requirements': requirements_data}
                        _cf_pub('requirements', data)
                        yield f"event: requirements\ndata: {json.dumps(data)}\n\n"
                    elif event['type'] == 'done':
                        full_content = event['content']
                        requirements_data = event.get('requirements', [])
                        completeness_assessment = event.get('completeness_assessment')
                        tool_use_id = event.get('tool_use_id', '')
                        tool_use_input = event.get('tool_use_input')

                        # Resolve project: conversation.project may be None if FK
                        # wasn't set at creation. Fall back to reverse OneToOne lookup.
                        project = conversation.project
                        if project is None:
                            project = getattr(conversation, 'as_main_project', None)
                            if project:
                                # Fix the missing FK for future lookups
                                conversation.project = project
                                conversation.save(update_fields=['project'])
                                logging.getLogger(__name__).info(
                                    f"Fixed conversation {conversation.id} project FK → {project.id}"
                                )

                        # Create assistant message with clean content and tool_use data
                        assistant_message = Message.objects.create(
                            conversation=conversation,
                            type='assistant',
                            content=full_content,
                            tool_use_id=tool_use_id,
                            tool_use_input=tool_use_input,
                        )
                        # Save assistant message to AA memory
                        try:
                            memory_store.append(user_id, 'assistant', full_content)
                        except Exception as e:
                            logging.getLogger(__name__).warning(f"Failed to save assistant message to AA memory: {e}")
                        # Process requirements - incremental update based on ID
                        requirements_created = []
                        requirements_updated = []
                        returned_ids = set()

                        if requirements_data:
                            for req in requirements_data:
                                if not req.get('content'):
                                    continue

                                req_id = req.get('id')  # 从 LLM 返回的数据获取 ID

                                if req_id:
                                    # 更新已有需求
                                    returned_ids.add(req_id)
                                    try:
                                        requirement = Requirement.objects.get(id=req_id, conversation=conversation)
                                        requirement.content = req['content']
                                        requirement.type = req.get('type', 'requirement')
                                        requirement.save()
                                        # 更新交付标准：先删除旧的，再创建新的
                                        requirement.delivery_standards.all().delete()
                                        for idx, ds_content in enumerate(req.get('delivery_standards', [])):
                                            DeliveryStandard.objects.create(
                                                requirement=requirement,
                                                content=ds_content,
                                                order=idx,
                                            )
                                        requirements_updated.append({
                                            'id': requirement.id,
                                            'content': requirement.content,
                                            'type': requirement.type,
                                            'delivery_standards': [
                                                {'id': ds.id, 'content': ds.content, 'order': ds.order}
                                                for ds in requirement.delivery_standards.all()
                                            ],
                                        })
                                    except Requirement.DoesNotExist:
                                        # ID 无效，当作新需求处理
                                        req_id = None

                                if not req_id:
                                    # 去重：检查该对话中是否已有相同内容的需求
                                    existing_req = Requirement.objects.filter(
                                        conversation=conversation,
                                        content=req['content'],
                                    ).first()
                                    if existing_req:
                                        # 更新已有需求而非重复创建
                                        existing_req.type = req.get('type', 'requirement')
                                        existing_req.save()
                                        existing_req.delivery_standards.all().delete()
                                        for idx, ds_content in enumerate(req.get('delivery_standards', [])):
                                            DeliveryStandard.objects.create(
                                                requirement=existing_req,
                                                content=ds_content,
                                                order=idx,
                                            )
                                        requirements_updated.append({
                                            'id': existing_req.id,
                                            'content': existing_req.content,
                                            'type': existing_req.type,
                                            'delivery_standards': [
                                                {'id': ds.id, 'content': ds.content, 'order': ds.order}
                                                for ds in existing_req.delivery_standards.all()
                                            ],
                                        })
                                    else:
                                        # 真正的新需求，创建
                                        requirement = Requirement.objects.create(
                                            conversation=conversation,
                                            content=req['content'],
                                            type=req.get('type', 'requirement'),
                                        )
                                        for idx, ds_content in enumerate(req.get('delivery_standards', [])):
                                            DeliveryStandard.objects.create(
                                                requirement=requirement,
                                                content=ds_content,
                                                order=idx,
                                            )
                                        requirements_created.append({
                                            'id': requirement.id,
                                            'content': requirement.content,
                                            'type': requirement.type,
                                            'delivery_standards': [
                                                {'id': ds.id, 'content': ds.content, 'order': ds.order}
                                                for ds in requirement.delivery_standards.all()
                                            ],
                                        })

                        # 注意：不删除未返回的需求（防止丢失）

                        # 回填 tool_use_input 中 id=None 的需求为真实 DB ID
                        if tool_use_input and isinstance(tool_use_input, dict) and 'requirements' in tool_use_input:
                            id_updated = False
                            all_processed = requirements_created + requirements_updated
                            for req_input in tool_use_input['requirements']:
                                if req_input.get('id') is None and req_input.get('content'):
                                    for processed in all_processed:
                                        if processed['content'] == req_input['content']:
                                            req_input['id'] = processed['id']
                                            id_updated = True
                                            break
                            if id_updated:
                                assistant_message.tool_use_input = tool_use_input
                                assistant_message.save(update_fields=['tool_use_input'])

                        # Ensure project.main_conversation is set
                        if project and not project.main_conversation_id:
                            project.main_conversation = conversation
                            project.save(update_fields=['main_conversation'])

                        # Save completeness assessment to conversation
                        # Also persist artifact_type and project_name here so
                        # they survive until the Project is created (which
                        # happens AFTER the conversation finishes).
                        artifact_type = event.get('artifact_type')
                        project_name = event.get('project_name')
                        deliverables = event.get('deliverables')
                        assessment = completeness_assessment or conversation.completeness_assessment or {}
                        if artifact_type:
                            assessment['artifact_type'] = artifact_type
                        if project_name:
                            assessment['project_name'] = project_name
                        if deliverables:
                            assessment['deliverables'] = deliverables
                        if assessment:
                            conversation.completeness_assessment = assessment
                            conversation.save(update_fields=['completeness_assessment', 'updated_at'])

                        # If project already exists, copy directly
                        if project_name and project:
                            current_name = project.name
                            if current_name.startswith('项目 ') or not current_name:
                                project.name = project_name
                                project.save(update_fields=['name'])
                                logging.getLogger(__name__).info(f"Updated project name to: {project_name}")

                        if artifact_type and project:
                            valid_types = {'web', 'document', 'code', 'design'}
                            if artifact_type in valid_types:
                                project.artifact_type = artifact_type
                                project.save(update_fields=['artifact_type', 'updated_at'])
                                logging.getLogger(__name__).info(f"Updated project artifact_type to: {artifact_type}")

                        done_data = {
                            'user_message': {'id': user_message.id, 'type': 'user', 'content': user_content},
                            'assistant_message': {'id': assistant_message.id, 'type': 'assistant', 'content': full_content},
                            'requirements_created': requirements_created,
                            'requirements_updated': requirements_updated,
                            'completeness_assessment': completeness_assessment,
                            'project_name': project_name,
                            'deliverables': deliverables,
                        }
                        _cf_pub('done', done_data)
                        yield f"event: done\ndata: {json.dumps(done_data)}\n\n"
                    elif event['type'] == 'feature_decisions':
                        decisions = event.get('decisions', {})

                        data = {'decisions': decisions}
                        _cf_pub('feature_decisions', data)
                        yield f"event: feature_decisions\ndata: {json.dumps(data)}\n\n"

                        # 2. 根据决策分发任务
                        if decisions.get('generate_prototype'):
                            # 使用用户原始消息作为设计指令（核心改动！）
                            instructions = user_content  # 直接使用用户输入，不用 AA 重组
                            action = decisions.get('prototype_action', 'create')

                            # For modify, look up existing design session from conversation
                            session_id = None
                            if action == 'modify':
                                from api.models import DesignSession as _DS
                                try:
                                    existing = _DS.objects.filter(
                                        conversation=conversation,
                                        status__in=['active', 'completed'],
                                    ).latest('updated_at')
                                    session_id = str(existing.id)
                                    logging.getLogger(__name__).info(f"[feature_decisions] Reusing existing design session: {session_id}")
                                except _DS.DoesNotExist:
                                    logging.getLogger(__name__).info("[feature_decisions] No existing session for modify, falling back to create")
                                    action = 'create'

                            try:
                                from api.services.design.tools import design_prototype_tool
                                import asyncio

                                logging.getLogger(__name__).info(f"[feature_decisions] Triggering design: action={action}, instructions={instructions[:50]}...")

                                # Get project and tenant info, create if needed
                                project = conversation.project
                                tenant = getattr(request, 'tenant', None)
                                if not project:
                                    # Auto-create project for design
                                    logging.getLogger(__name__).info("[feature_decisions] Creating project for conversation")
                                    project = Project.objects.create(
                                        name=f"设计项目 {conversation.id}",
                                        description="自动创建的设计项目",
                                        tenant=tenant,
                                    )
                                    conversation.project = project
                                    conversation.save(update_fields=['project'])
                                    logging.getLogger(__name__).info(f"[feature_decisions] Created project {project.id}")

                                tenant_id = str(project.tenant_id) if project.tenant_id else (str(tenant.id) if tenant else None)
                                project_id = str(project.id)

                                # Notify frontend that design is starting
                                ds_data = {'action': action, 'instructions': instructions}
                                _cf_pub('design_start', ds_data)
                                yield f"event: design_start\ndata: {json.dumps(ds_data)}\n\n"

                                # Execute design tool in background thread with keepalive
                                import threading
                                import queue as queue_mod

                                result_queue = queue_mod.Queue()

                                def _run_design_thread():
                                    try:
                                        _loop = asyncio.new_event_loop()
                                        asyncio.set_event_loop(_loop)
                                        try:
                                            async def _collect():
                                                async for resp in design_prototype_tool(
                                                    action=action,
                                                    instructions=instructions,
                                                    conversation_id=str(conversation.id),
                                                    project_id=project_id,
                                                    tenant_id=tenant_id,
                                                    session_id=session_id,
                                                ):
                                                    result_queue.put(('result', resp))
                                                result_queue.put(('done', None))
                                            _loop.run_until_complete(_collect())
                                        finally:
                                            _loop.close()
                                    except Exception as _e:
                                        result_queue.put(('error', _e))

                                design_thread = threading.Thread(target=_run_design_thread, daemon=True)
                                design_thread.start()

                                # Process results with keepalive heartbeats
                                while True:
                                    try:
                                        item = result_queue.get(timeout=15)
                                        msg_type, payload = item
                                        if msg_type == 'result':
                                            response = payload
                                            if response.content == "design_session_ready" and response.metadata:
                                                # Session created, send sessionId to frontend early
                                                ready_session_id = response.metadata.get('session_id')
                                                logging.getLogger(__name__).info(f"[design_session_ready] session_id={ready_session_id}")
                                                dsr_data = {'session_id': ready_session_id, 'action': action}
                                                _cf_pub('design_session_ready', dsr_data)
                                                yield f"event: design_session_ready\ndata: {json.dumps(dsr_data)}\n\n"
                                            elif response.is_last:
                                                design_data = {
                                                    'content': response.content,
                                                    'session_id': response.metadata.get('session_id') if response.metadata else None,
                                                    'epgz_url': response.metadata.get('epgz_url') if response.metadata else None,
                                                }
                                                logging.getLogger(__name__).info(f"[design_done] session_id={design_data.get('session_id')}, epgz_url={design_data.get('epgz_url')[:50] if design_data.get('epgz_url') else None}")
                                                _cf_pub('design_done', design_data)
                                                yield f"event: design_done\ndata: {json.dumps(design_data)}\n\n"
                                            else:
                                                do_data = {'operation': response.content}
                                                _cf_pub('design_operation', do_data)
                                                yield f"event: design_operation\ndata: {json.dumps(do_data)}\n\n"
                                        elif msg_type == 'done':
                                            break
                                        elif msg_type == 'error':
                                            raise payload
                                    except queue_mod.Empty:
                                        # Send SSE keepalive comment to prevent ALB idle timeout
                                        yield f": keepalive\n\n"

                            except ImportError as e:
                                logging.getLogger(__name__).warning(f"[feature_decisions] Design tools not available: {e}")
                                de_data = {'error': 'Design tools not available'}
                                _cf_pub('design_error', de_data)
                                yield f"event: design_error\ndata: {json.dumps(de_data)}\n\n"
                            except Exception as e:
                                logging.getLogger(__name__).exception("[feature_decisions] Error executing design tool")
                                de_data = {'error': str(e)}
                                _cf_pub('design_error', de_data)
                                yield f"event: design_error\ndata: {json.dumps(de_data)}\n\n"

                        # 预留：处理 generate_image
                        if decisions.get('generate_image'):
                            # TODO: 调用生图服务
                            logging.getLogger(__name__).info("[feature_decisions] generate_image=true (not implemented yet)")

                    elif event['type'] == 'error':
                        err_data = {'error': event['content']}
                        _cf_pub('error', err_data)
                        yield f"event: error\ndata: {json.dumps(err_data)}\n\n"
            except Exception as e:
                yield f"event: error\ndata: {json.dumps({'error': str(e)})}\n\n"

        response = StreamingHttpResponse(
            event_stream(),
            content_type='text/event-stream',
        )
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response

    @extend_schema(
        summary="Extract requirements from conversation",
        description="""
        Re-analyze the entire conversation and extract/update all requirements.

        This is useful when you want to refresh the requirements list
        based on the full conversation context.
        """,
        tags=["Conversations"],
        responses={200: RequirementSerializer(many=True)},
    )
    @action(detail=True, methods=["post"])
    def extract_requirements(self, request, pk=None):
        """Extract all requirements from conversation history."""
        from .chat_service import get_extractor

        conversation = self.get_object()

        # Get conversation history
        messages = [
            {'type': msg.type, 'content': msg.content}
            for msg in conversation.messages.order_by('created_at')
        ]

        if not messages:
            return Response([])

        # Extract requirements
        extractor = get_extractor()
        try:
            extracted_list = extractor.extract_sync(messages)
        except Exception as e:
            return Response(
                {'error': f'Extraction error: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Clear existing requirements and create new ones
        conversation.requirements.all().delete()

        requirements = []
        for extracted in extracted_list:
            if not extracted.content:
                continue

            requirement = Requirement.objects.create(
                conversation=conversation,
                content=extracted.content,
                type=extracted.type,
            )
            for idx, ds_content in enumerate(extracted.delivery_standards):
                DeliveryStandard.objects.create(
                    requirement=requirement,
                    content=ds_content,
                    order=idx,
                )
            requirements.append(requirement)

        return Response(RequirementSerializer(requirements, many=True).data)

    # ------------------------------------------------------------------
    # Execution-time AA chat endpoints (PokeBall)
    # ------------------------------------------------------------------

    @extend_schema(
        summary="Send message to AA during execution",
        tags=["Conversations"],
    )
    @action(detail=True, methods=["post"], url_path="chat-exec")
    def chat_exec(self, request, pk=None):
        """Push user message to Redis queue for AA processing in ECS."""
        import json

        conversation = self.get_object()
        content = request.data.get("content", "").strip()
        if not content:
            return Response(
                {"error": "content is required"}, status=status.HTTP_400_BAD_REQUEST,
            )

        project = Project.objects.filter(main_conversation=conversation).first()
        if not project:
            return Response(
                {"error": "No project linked"}, status=status.HTTP_404_NOT_FOUND,
            )

        from execution.models import ExecutionRound

        active_round = (
            ExecutionRound.objects
            .filter(project=project, status="running")
            .order_by("-started_at")
            .first()
        )
        if not active_round:
            return Response(
                {"error": "No active execution"}, status=status.HTTP_404_NOT_FOUND,
            )

        # Save user message to DB
        Message.objects.create(
            conversation=conversation, type="user", content=content,
        )

        # Push to Redis queue for AA chat loop in ECS
        from observability.pubsub import _get_redis_client

        redis_client = _get_redis_client()
        if redis_client:
            tenant = getattr(request, "tenant", None)
            redis_client.lpush(
                f"aa_chat:{active_round.id}",
                json.dumps({
                    "content": content,
                    "conversation_id": str(conversation.id),
                    "project_id": str(project.id),
                    "tenant_id": str(tenant.id) if tenant else "",
                }),
            )

        return Response({"status": "sent"}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary="Confirm an AA proposal for requirement changes",
        tags=["Conversations"],
    )
    @action(detail=True, methods=["post"], url_path="confirm-proposal")
    def confirm_proposal(self, request, pk=None):
        """Apply a cached AA proposal: create/update/cancel requirements."""
        import json

        from django.db import transaction
        from django.utils import timezone
        from observability.pubsub import _get_redis_client, publish_event

        conversation = self.get_object()
        proposal_id = request.data.get("proposal_id", "")
        if not proposal_id:
            return Response(
                {"error": "proposal_id is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        redis_client = _get_redis_client()
        if not redis_client:
            return Response(
                {"error": "Redis unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        proposal_json = redis_client.get(f"aa_proposal:{proposal_id}")
        if not proposal_json:
            return Response(
                {"error": "Proposal expired or not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        proposal = json.loads(proposal_json)

        # Resolve project + active round for event publishing
        project = Project.objects.filter(main_conversation=conversation).first()
        active_round = None
        tenant = getattr(request, "tenant", None)
        if project:
            from execution.models import ExecutionRound

            active_round = (
                ExecutionRound.objects
                .filter(project=project, status="running")
                .order_by("-started_at")
                .first()
            )

        def _publish_req_event(req, change_type):
            if not project or not active_round or not tenant:
                return
            data = {
                "change_type": change_type,
                "requirement_id": req.id,
                "content": req.content if change_type != "deleted" else None,
                "type": req.type,
                "delivery_standards": list(
                    req.delivery_standards.values_list("content", flat=True)
                ) if change_type != "deleted" else None,
                "project_id": str(project.id),
                "conversation_id": str(conversation.id),
            }
            publish_event(
                tenant_id=str(tenant.id),
                event_type="requirement_changed",
                data=data,
                project_id=str(project.id),
                execution_round_id=str(active_round.id),
            )

        with transaction.atomic():
            for change in proposal.get("changes", []):
                act = change.get("action")
                req_id = change.get("requirement_id")

                if act == "keep":
                    continue

                elif act == "cancel":
                    req = Requirement.objects.get(
                        id=req_id, conversation=conversation,
                    )
                    req.status = "cancelled"
                    req.cancelled_at = timezone.now()
                    req.cancelled_reason = change.get("reason", "")
                    req.save(update_fields=[
                        "status", "cancelled_at", "cancelled_reason",
                    ])
                    _publish_req_event(req, "deleted")

                elif act == "update":
                    req = Requirement.objects.get(
                        id=req_id, conversation=conversation,
                    )
                    req.content = change.get("new_content", req.content)
                    req.save(update_fields=["content"])
                    req.delivery_standards.all().delete()
                    for idx, ds in enumerate(
                        change.get("new_delivery_standards", [])
                    ):
                        DeliveryStandard.objects.create(
                            requirement=req, content=ds, order=idx,
                        )
                    _publish_req_event(req, "updated")

                elif act == "create":
                    req = Requirement.objects.create(
                        conversation=conversation,
                        content=change.get("new_content", ""),
                        type=change.get("type", "requirement"),
                    )
                    for idx, ds in enumerate(
                        change.get("new_delivery_standards", [])
                    ):
                        DeliveryStandard.objects.create(
                            requirement=req, content=ds, order=idx,
                        )
                    _publish_req_event(req, "created")

        # Save AA explanation as assistant message
        explanation = proposal.get("explanation", "")
        if explanation:
            Message.objects.create(
                conversation=conversation,
                type="assistant",
                content=explanation,
            )

        redis_client.delete(f"aa_proposal:{proposal_id}")
        return Response({"status": "confirmed"})


@extend_schema_view(
    list=extend_schema(summary="List all messages", tags=["Messages"]),
    retrieve=extend_schema(summary="Get message details", tags=["Messages"]),
    create=extend_schema(summary="Create a new message", tags=["Messages"]),
    update=extend_schema(summary="Update a message", tags=["Messages"]),
    partial_update=extend_schema(
        summary="Partially update a message", tags=["Messages"]
    ),
    destroy=extend_schema(summary="Delete a message", tags=["Messages"]),
)
class MessageViewSet(viewsets.ModelViewSet):
    """ViewSet for Message CRUD operations."""

    queryset = Message.objects.all()
    serializer_class = MessageSerializer
    filterset_fields = ["conversation", "type"]


@extend_schema_view(
    list=extend_schema(summary="List all requirements", tags=["Requirements"]),
    retrieve=extend_schema(summary="Get requirement details", tags=["Requirements"]),
    create=extend_schema(summary="Create a new requirement", tags=["Requirements"]),
    update=extend_schema(summary="Update a requirement", tags=["Requirements"]),
    partial_update=extend_schema(
        summary="Partially update a requirement", tags=["Requirements"]
    ),
    destroy=extend_schema(summary="Delete a requirement", tags=["Requirements"]),
)
class RequirementViewSet(viewsets.ModelViewSet):
    """ViewSet for Requirement CRUD operations."""

    queryset = Requirement.objects.all()
    filterset_fields = ["conversation", "type"]

    def get_serializer_class(self):
        if self.action in ["create", "update", "partial_update"]:
            return RequirementCreateSerializer
        return RequirementSerializer

    def get_queryset(self):
        """Default to active requirements; pass ?include_cancelled=true for all."""
        qs = super().get_queryset()
        include_cancelled = self.request.query_params.get("include_cancelled", "").lower()
        if include_cancelled not in ("true", "1", "yes"):
            qs = qs.filter(status="active")
        return qs

    # ------------------------------------------------------------------
    # Publish requirement_changed events during active execution
    # ------------------------------------------------------------------

    def _publish_requirement_event(
        self, requirement: Requirement, change_type: str,
    ) -> None:
        """Publish requirement_changed event if an execution is running.

        Traces: Requirement → Conversation → Project → ExecutionRound(running).
        """
        conversation = requirement.conversation
        if not conversation:
            return

        try:
            project = Project.objects.get(main_conversation=conversation)
        except Project.DoesNotExist:
            return

        from execution.models import ExecutionRound

        active_round = (
            ExecutionRound.objects
            .filter(project=project, status="running")
            .order_by("-started_at")
            .first()
        )
        if not active_round:
            return

        tenant = getattr(self.request, "tenant", None)
        if not tenant:
            return

        from observability.pubsub import publish_event

        data = {
            "change_type": change_type,
            "requirement_id": requirement.id,
            "content": requirement.content if change_type != "deleted" else None,
            "type": requirement.type,
            "delivery_standards": list(
                requirement.delivery_standards.values_list("content", flat=True)
            ) if change_type != "deleted" else None,
            "project_id": str(project.id),
            "conversation_id": str(conversation.id),
        }
        publish_event(
            tenant_id=str(tenant.id),
            event_type="requirement_changed",
            data=data,
            project_id=str(project.id),
            execution_round_id=str(active_round.id),
        )

    def perform_create(self, serializer):
        """Publish requirement_changed on create."""
        instance = serializer.save()
        self._publish_requirement_event(instance, "created")

    def perform_update(self, serializer):
        """Publish requirement_changed on update."""
        instance = serializer.save()
        self._publish_requirement_event(instance, "updated")

    def perform_destroy(self, instance):
        """Soft-delete: set status='cancelled' instead of physical delete."""
        from django.utils import timezone

        instance.status = "cancelled"
        instance.cancelled_at = timezone.now()
        instance.save(update_fields=["status", "cancelled_at"])
        self._publish_requirement_event(instance, "deleted")


@extend_schema_view(
    list=extend_schema(
        summary="List all delivery standards", tags=["Delivery Standards"]
    ),
    retrieve=extend_schema(
        summary="Get delivery standard details", tags=["Delivery Standards"]
    ),
    create=extend_schema(
        summary="Create a new delivery standard", tags=["Delivery Standards"]
    ),
    update=extend_schema(
        summary="Update a delivery standard", tags=["Delivery Standards"]
    ),
    partial_update=extend_schema(
        summary="Partially update a delivery standard", tags=["Delivery Standards"]
    ),
    destroy=extend_schema(
        summary="Delete a delivery standard", tags=["Delivery Standards"]
    ),
)
class DeliveryStandardViewSet(viewsets.ModelViewSet):
    """ViewSet for DeliveryStandard CRUD operations."""

    queryset = DeliveryStandard.objects.all()
    serializer_class = DeliveryStandardSerializer
    filterset_fields = ["requirement"]


@extend_schema_view(
    list=extend_schema(summary="List all team members", tags=["Team Members"]),
    retrieve=extend_schema(summary="Get team member details", tags=["Team Members"]),
    create=extend_schema(summary="Add a team member", tags=["Team Members"]),
    update=extend_schema(summary="Update a team member", tags=["Team Members"]),
    partial_update=extend_schema(
        summary="Partially update a team member", tags=["Team Members"]
    ),
    destroy=extend_schema(summary="Remove a team member", tags=["Team Members"]),
)
class TeamMemberViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for TeamMember CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = TeamMember.objects.all()
    serializer_class = TeamMemberSerializer
    filterset_fields = ["project", "agent"]

    @extend_schema(
        summary="Batch add team members",
        description="Add multiple team members to a project in a single request.",
        tags=["Team Members"],
        request={
            "type": "object",
            "properties": {
                "project_id": {"type": "integer", "description": "Project ID"},
                "members": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "agent_id": {"type": "integer"},
                            "role": {"type": "string"},
                        },
                        "required": ["agent_id", "role"],
                    },
                },
            },
            "required": ["project_id", "members"],
        },
        responses={201: TeamMemberSerializer(many=True)},
    )
    @action(detail=False, methods=["post"], url_path="batch-add")
    def batch_add(self, request):
        """Batch add team members to a project."""
        from django.db import transaction

        project_id = request.data.get("project_id")
        members_data = request.data.get("members", [])

        if not project_id:
            return Response(
                {"error": "project_id is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not members_data:
            return Response(
                {"error": "members list is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            project = Project.objects.get(pk=project_id)
        except Project.DoesNotExist:
            return Response(
                {"error": "Project not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Verify tenant access
        tenant = getattr(request, "tenant", None)
        if tenant and project.tenant and project.tenant != tenant:
            return Response(
                {"error": "Access denied"},
                status=status.HTTP_403_FORBIDDEN,
            )

        created_members = []
        errors = []

        with transaction.atomic():
            for item in members_data:
                agent_id = item.get("agent_id")
                role = item.get("role", "")

                if not agent_id:
                    errors.append({"role": role, "error": "agent_id is required"})
                    continue

                try:
                    agent = Agent.objects.get(pk=agent_id)
                except Agent.DoesNotExist:
                    errors.append({"role": role, "error": f"Agent {agent_id} not found"})
                    continue

                try:
                    member = TeamMember.objects.create(
                        project=project,
                        agent=agent,
                        role=role or agent.duty or agent.name,
                        status=TeamMember.MemberStatus.AWAIT,
                        time_spent="0mins",
                        cost=0,
                        progress=0,
                        progress_total=100,
                    )
                    created_members.append(member)
                except Exception as e:
                    errors.append({"role": role, "error": str(e)})

            # Update project member count
            project.member_count = project.team_members.count()
            project.save(update_fields=["member_count", "updated_at"])

        response_data = {
            "created": TeamMemberSerializer(created_members, many=True).data,
            "success_count": len(created_members),
            "error_count": len(errors),
        }
        if errors:
            response_data["errors"] = errors

        return Response(response_data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    list=extend_schema(summary="List all tasks", tags=["Tasks"]),
    retrieve=extend_schema(summary="Get task details", tags=["Tasks"]),
    create=extend_schema(summary="Create a new task", tags=["Tasks"]),
    update=extend_schema(summary="Update a task", tags=["Tasks"]),
    partial_update=extend_schema(summary="Partially update a task", tags=["Tasks"]),
    destroy=extend_schema(summary="Delete a task", tags=["Tasks"]),
)
class TaskViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Task CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = Task.objects.all()
    serializer_class = TaskSerializer
    filterset_fields = ["project", "agent", "status", "agent_type"]


# ============ Agent Detail Panel ViewSets ============


@extend_schema_view(
    list=extend_schema(summary="List all agent thinkings", tags=["Agent Detail"]),
    retrieve=extend_schema(summary="Get agent thinking details", tags=["Agent Detail"]),
    create=extend_schema(summary="Create agent thinking", tags=["Agent Detail"]),
    update=extend_schema(summary="Update agent thinking", tags=["Agent Detail"]),
    partial_update=extend_schema(
        summary="Partially update agent thinking", tags=["Agent Detail"]
    ),
    destroy=extend_schema(summary="Delete agent thinking", tags=["Agent Detail"]),
)
class AgentThinkingViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for AgentThinking CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = AgentThinking.objects.all()
    serializer_class = AgentThinkingSerializer
    filterset_fields = ["agent", "project"]


@extend_schema_view(
    list=extend_schema(summary="List all agent task items", tags=["Agent Detail"]),
    retrieve=extend_schema(summary="Get agent task item details", tags=["Agent Detail"]),
    create=extend_schema(summary="Create agent task item", tags=["Agent Detail"]),
    update=extend_schema(summary="Update agent task item", tags=["Agent Detail"]),
    partial_update=extend_schema(
        summary="Partially update agent task item", tags=["Agent Detail"]
    ),
    destroy=extend_schema(summary="Delete agent task item", tags=["Agent Detail"]),
)
class AgentTaskItemViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for AgentTaskItem CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = AgentTaskItem.objects.all()
    serializer_class = AgentTaskItemSerializer
    filterset_fields = ["agent", "project", "category", "is_checked"]


@extend_schema_view(
    list=extend_schema(summary="List all agent collaborations", tags=["Agent Detail"]),
    retrieve=extend_schema(
        summary="Get agent collaboration details", tags=["Agent Detail"]
    ),
    create=extend_schema(summary="Create agent collaboration", tags=["Agent Detail"]),
    update=extend_schema(summary="Update agent collaboration", tags=["Agent Detail"]),
    partial_update=extend_schema(
        summary="Partially update agent collaboration", tags=["Agent Detail"]
    ),
    destroy=extend_schema(summary="Delete agent collaboration", tags=["Agent Detail"]),
)
class AgentCollaborationViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for AgentCollaboration CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = AgentCollaboration.objects.all()
    serializer_class = AgentCollaborationSerializer
    filterset_fields = ["agent", "project", "direction", "from_agent", "to_agent"]


# ============ File Management ViewSets ============


@extend_schema_view(
    list=extend_schema(summary="List all folders", tags=["Files"]),
    retrieve=extend_schema(summary="Get folder details", tags=["Files"]),
    create=extend_schema(summary="Create a folder", tags=["Files"]),
    update=extend_schema(summary="Update a folder", tags=["Files"]),
    partial_update=extend_schema(summary="Partially update a folder", tags=["Files"]),
    destroy=extend_schema(summary="Delete a folder", tags=["Files"]),
)
class FolderViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for Folder CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = Folder.objects.all()
    filterset_fields = ["project", "parent"]

    def get_serializer_class(self):
        if self.action == "list":
            return FolderListSerializer
        return FolderSerializer


@extend_schema_view(
    list=extend_schema(summary="List all files", tags=["Files"]),
    retrieve=extend_schema(summary="Get file details", tags=["Files"]),
    create=extend_schema(summary="Create a file", tags=["Files"]),
    update=extend_schema(summary="Update a file", tags=["Files"]),
    partial_update=extend_schema(summary="Partially update a file", tags=["Files"]),
    destroy=extend_schema(summary="Delete a file", tags=["Files"]),
)
class FileViewSet(ProjectTenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for File CRUD operations.

    Tenant-isolated through project relationship.
    """

    queryset = File.objects.all()
    serializer_class = FileSerializer
    filterset_fields = ["project", "folder", "file_type"]

    # 可预览文件的类型和扩展名
    PREVIEWABLE_FILE_TYPES = ["document", "spreadsheet", "presentation"]
    PREVIEWABLE_EXTENSIONS = [
        ".pdf", ".doc", ".docx", ".xls", ".xlsx",
        ".ppt", ".pptx", ".txt", ".md"
    ]

    @extend_schema(
        summary="Search files",
        tags=["Files"],
        responses={200: FileSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def search(self, request):
        """Search files by name."""
        query = request.query_params.get("q", "")
        project_id = request.query_params.get("project")
        files = self.get_queryset().filter(name__icontains=query)
        if project_id:
            files = files.filter(project_id=project_id)
        serializer = self.get_serializer(files, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Search previewable files",
        tags=["Files"],
        responses={200: FileSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="search-previewable")
    def search_previewable(self, request):
        """Search previewable files (documents, spreadsheets, presentations).

        Query parameters:
        - q: Search query (matches file name, case-insensitive)
        - project: Filter by project ID
        """
        from django.db.models import Q

        query = request.query_params.get("q", "")
        project_id = request.query_params.get("project")

        # 构建可预览文件的筛选条件
        # 条件1: file_type 在可预览类型列表中
        type_filter = Q(file_type__in=self.PREVIEWABLE_FILE_TYPES)

        # 条件2: 文件扩展名匹配
        extension_filter = Q()
        for ext in self.PREVIEWABLE_EXTENSIONS:
            extension_filter |= Q(name__iendswith=ext)

        # 组合条件：类型匹配 OR 扩展名匹配
        files = self.get_queryset().filter(type_filter | extension_filter)

        # 按项目筛选
        if project_id:
            files = files.filter(project_id=project_id)

        # 按名称搜索
        if query:
            files = files.filter(name__icontains=query)

        serializer = self.get_serializer(files, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Get previewable files",
        tags=["Files"],
        responses={200: FileSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], url_path="previewable")
    def previewable(self, request):
        """Get all previewable files (documents, spreadsheets, presentations).

        Query parameters:
        - project: Filter by project ID
        """
        from django.db.models import Q

        project_id = request.query_params.get("project")

        # 构建可预览文件的筛选条件
        type_filter = Q(file_type__in=self.PREVIEWABLE_FILE_TYPES)
        extension_filter = Q()
        for ext in self.PREVIEWABLE_EXTENSIONS:
            extension_filter |= Q(name__iendswith=ext)

        files = self.get_queryset().filter(type_filter | extension_filter)

        if project_id:
            files = files.filter(project_id=project_id)

        serializer = self.get_serializer(files, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Get presigned URL for file upload",
        tags=["Files"],
        request={
            "application/json": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "Original filename"},
                    "content_type": {"type": "string", "description": "MIME type"},
                    "size": {"type": "integer", "description": "File size in bytes"},
                    "conversation_id": {"type": "integer", "description": "Conversation ID"},
                },
                "required": ["filename", "content_type", "size", "conversation_id"],
            }
        },
        responses={
            200: {
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer"},
                    "upload_url": {"type": "string"},
                    "s3_key": {"type": "string"},
                },
            }
        },
    )
    @action(detail=False, methods=["post"], url_path="presigned-upload")
    def presigned_upload(self, request):
        """Get presigned URL for uploading file to S3.

        Creates a pending File record and returns presigned PUT URL.
        After upload completes, call confirm-upload to finalize.
        """
        from .services.s3_upload import (
            generate_upload_key,
            generate_presigned_upload_url,
            MAX_FILE_SIZE,
        )

        filename = request.data.get("filename")
        content_type = request.data.get("content_type", "application/octet-stream")
        size = request.data.get("size", 0)
        conversation_id = request.data.get("conversation_id")

        if not filename:
            return Response(
                {"error": "filename is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not conversation_id:
            return Response(
                {"error": "conversation_id is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if size > MAX_FILE_SIZE:
            return Response(
                {"error": f"File too large. Max size is {MAX_FILE_SIZE // (1024*1024)}MB"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Get conversation to find project
        try:
            conversation = Conversation.objects.get(id=conversation_id)
        except Conversation.DoesNotExist:
            return Response(
                {"error": "Conversation not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Generate S3 key
        s3_key = generate_upload_key(conversation_id, filename)

        # Generate presigned URL
        upload_url = generate_presigned_upload_url(s3_key, content_type)
        if not upload_url:
            return Response(
                {"error": "Failed to generate upload URL. S3 may not be configured."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Determine file type from extension/mime
        file_type = self._detect_file_type(filename, content_type)

        # Create pending File record (url empty = pending)
        file_obj = File.objects.create(
            project=conversation.project,
            name=filename,
            file_type=file_type,
            size=size,
            mime_type=content_type,
            url="",  # Empty = pending upload
            description=s3_key,  # Temporarily store s3_key in description
        )

        return Response({
            "file_id": file_obj.id,
            "upload_url": upload_url,
            "s3_key": s3_key,
        })

    @extend_schema(
        summary="Confirm file upload completed",
        tags=["Files"],
        responses={200: FileSerializer},
    )
    @action(detail=True, methods=["post"], url_path="confirm-upload")
    def confirm_upload(self, request, pk=None):
        """Confirm that file upload to S3 has completed.

        Updates the File record with the final URL.
        """
        from .services.s3_upload import check_file_exists, get_file_url

        try:
            file_obj = File.objects.get(pk=pk)
        except File.DoesNotExist:
            return Response(
                {"error": "File not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Get s3_key from description (where we stored it temporarily)
        s3_key = file_obj.description

        if not s3_key or not s3_key.startswith("uploads/"):
            return Response(
                {"error": "Invalid file state"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Verify file exists in S3
        if not check_file_exists(s3_key):
            return Response(
                {"error": "File not found in S3. Upload may have failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Update file with final URL
        file_url = get_file_url(s3_key)
        file_obj.url = file_url or s3_key
        file_obj.description = ""  # Clear temporary s3_key storage
        file_obj.content_status = "uploaded"
        file_obj.save(
            update_fields=[
                "url", "description", "content_status", "updated_at",
            ]
        )

        # Trigger async content extraction
        try:
            from api.tasks.file_processing import extract_file_content
            extract_file_content.delay(file_obj.id)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                f"Failed to queue file extraction for {file_obj.id}: {e}"
            )

        serializer = self.get_serializer(file_obj)
        return Response(serializer.data)

    def _detect_file_type(self, filename: str, mime_type: str) -> str:
        """Detect file type from filename and mime type.

        Args:
            filename (`str`):
                Original filename
            mime_type (`str`):
                MIME type

        Returns:
            `str`:
                File type choice value
        """
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""

        # Check by extension first
        doc_exts = {"pdf", "doc", "docx", "txt", "md", "rtf"}
        image_exts = {"jpg", "jpeg", "png", "gif", "webp", "svg", "bmp"}
        video_exts = {"mp4", "mov", "avi", "mkv", "webm"}
        spreadsheet_exts = {"xls", "xlsx", "csv"}
        presentation_exts = {"ppt", "pptx"}
        code_exts = {"py", "js", "ts", "jsx", "tsx", "java", "c", "cpp", "h", "go", "rs", "rb", "php"}

        if ext in doc_exts:
            return File.FileType.DOCUMENT
        if ext in image_exts:
            return File.FileType.IMAGE
        if ext in video_exts:
            return File.FileType.VIDEO
        if ext in spreadsheet_exts:
            return File.FileType.SPREADSHEET
        if ext in presentation_exts:
            return File.FileType.PRESENTATION
        if ext in code_exts:
            return File.FileType.CODE

        # Fallback to mime type
        if mime_type.startswith("image/"):
            return File.FileType.IMAGE
        if mime_type.startswith("video/"):
            return File.FileType.VIDEO
        if mime_type.startswith("text/"):
            return File.FileType.DOCUMENT

        return File.FileType.OTHER


# ============ Combined Endpoints ============


@extend_schema_view(
    list=extend_schema(summary="List all agents", tags=["Agents"]),
    retrieve=extend_schema(summary="Get agent details", tags=["Agents"]),
    create=extend_schema(summary="Create a new agent", tags=["Agents"]),
    update=extend_schema(summary="Update an agent", tags=["Agents"]),
    partial_update=extend_schema(summary="Partially update an agent", tags=["Agents"]),
    destroy=extend_schema(summary="Delete an agent", tags=["Agents"]),
)
class AgentViewSetExtended(AgentViewSet):
    """Extended AgentViewSet with detail panel endpoint."""

    @extend_schema(
        summary="Get agent detail panel data",
        tags=["Agent Detail"],
        responses={200: AgentDetailPanelSerializer},
    )
    @action(detail=True, methods=["get"], url_path="detail-panel")
    def detail_panel(self, request, pk=None):
        """Get complete detail panel data for an agent in a project."""
        agent = self.get_object()
        project_id = request.query_params.get("project")

        if not project_id:
            return Response(
                {"error": "project query parameter is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            project = Project.objects.get(id=project_id)
        except Project.DoesNotExist:
            return Response(
                {"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND
            )

        thinking = AgentThinking.objects.filter(
            agent=agent, project=project
        ).first()
        task_items = AgentTaskItem.objects.filter(agent=agent, project=project)
        collaborations = AgentCollaboration.objects.filter(agent=agent, project=project)

        data = {
            "agent": agent,
            "thinking": thinking,
            "task_items": task_items,
            "collaborations": collaborations,
        }

        serializer = AgentDetailPanelSerializer(data)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(summary="List all projects", tags=["Projects"]),
    retrieve=extend_schema(summary="Get project details", tags=["Projects"]),
    create=extend_schema(summary="Create a new project", tags=["Projects"]),
    update=extend_schema(summary="Update a project", tags=["Projects"]),
    partial_update=extend_schema(
        summary="Partially update a project", tags=["Projects"]
    ),
    destroy=extend_schema(summary="Delete a project", tags=["Projects"]),
)
class ProjectViewSetExtended(ProjectViewSet):
    """Extended ProjectViewSet with file tree endpoint."""

    @extend_schema(
        summary="Get project file tree",
        tags=["Files"],
        responses={200: FileTreeSerializer},
    )
    @action(detail=True, methods=["get"], url_path="file-tree")
    def file_tree(self, request, pk=None):
        """Get complete file tree for a project.

        Combines data from:
        1. File/Folder models (legacy/manual uploads)
        2. ExecutionArtifact model (auto-generated from execution)
        """
        project = self.get_object()

        # Get root folders (no parent)
        root_folders = Folder.objects.filter(project=project, parent__isnull=True)
        # Get root files (no folder)
        root_files = File.objects.filter(project=project, folder__isnull=True)
        # Get total file count from File model
        total_files = File.objects.filter(project=project).count()

        # Also get files from ExecutionArtifact
        from execution.models import ExecutionArtifact
        artifacts = ExecutionArtifact.objects.filter(
            execution_round__project=project
        ).order_by('-updated_at')

        # Build artifact files list (convert to File-like structure)
        artifact_files = []
        artifact_folders = {}  # Track folders from artifact paths

        for artifact in artifacts:
            file_path = artifact.file_path or artifact.file_name
            if not file_path:
                continue

            # Parse path to extract folder structure
            parts = file_path.split('/')
            if len(parts) > 1:
                # Has folder structure
                folder_name = parts[0]
                if folder_name not in artifact_folders:
                    artifact_folders[folder_name] = {
                        'name': folder_name,
                        'files': [],
                    }
                artifact_folders[folder_name]['files'].append({
                    'id': str(artifact.id),
                    'name': '/'.join(parts[1:]),
                    'file_path': file_path,
                    'size_bytes': artifact.size_bytes or 0,
                    'artifact_type': artifact.artifact_type,
                    'language': artifact.language or '',
                    'created_at': artifact.created_at.isoformat() if artifact.created_at else None,
                    'updated_at': artifact.updated_at.isoformat() if artifact.updated_at else None,
                })
            else:
                # Root level file
                artifact_files.append({
                    'id': str(artifact.id),
                    'name': file_path,
                    'file_path': file_path,
                    'size_bytes': artifact.size_bytes or 0,
                    'artifact_type': artifact.artifact_type,
                    'language': artifact.language or '',
                    'created_at': artifact.created_at.isoformat() if artifact.created_at else None,
                    'updated_at': artifact.updated_at.isoformat() if artifact.updated_at else None,
                })

        # Combine counts
        total_artifacts = artifacts.count()
        combined_total = total_files + total_artifacts

        data = {
            "total_files": combined_total,
            "folders": root_folders,
            "root_files": root_files,
            # Include artifact data separately for frontend flexibility
            "artifact_folders": list(artifact_folders.values()),
            "artifact_files": artifact_files,
            "artifact_count": total_artifacts,
        }

        serializer = FileTreeSerializer(data)
        return Response(serializer.data)


class ProjectDecisionViewSet(viewsets.ModelViewSet):
    """ViewSet for project decisions.

    Provides CRUD operations for project-level technology and
    architecture decisions.

    Tenant-isolated through project relationship.

    Endpoints:
        GET /api/v1/decisions/                  - List all decisions
        GET /api/v1/decisions/{id}/             - Get decision details
        POST /api/v1/decisions/                 - Create new decision
        GET /api/v1/projects/{id}/decisions/    - List project decisions (via ProjectViewSet)
    """

    queryset = ProjectDecision.objects.all()
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_serializer_class(self):
        if self.action == 'list':
            return ProjectDecisionListSerializer
        if self.action == 'create':
            return ProjectDecisionCreateSerializer
        return ProjectDecisionSerializer

    def get_queryset(self):
        qs = super().get_queryset()

        # Tenant isolation
        tenant = getattr(self.request, 'tenant', None)
        if tenant:
            qs = qs.filter(project__tenant=tenant)
        else:
            qs = qs.none()

        # Filter by project
        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        # Filter by category
        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category=category)

        # Filter by active status (default: only active)
        include_inactive = self.request.query_params.get('include_inactive', 'false')
        if include_inactive.lower() != 'true':
            qs = qs.filter(is_active=True)

        # Filter by execution round
        round_id = self.request.query_params.get('execution_round')
        if round_id:
            qs = qs.filter(execution_round_id=round_id)

        return qs.select_related('project', 'made_by_agent', 'execution_round')


class ProjectFileRegistryViewSet(viewsets.ModelViewSet):
    """ViewSet for project file registry.

    Tenant-isolated through project relationship.
    """

    queryset = ProjectFileRegistry.objects.all()
    serializer_class = ProjectFileRegistrySerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        qs = super().get_queryset()

        # Tenant isolation
        tenant = getattr(self.request, 'tenant', None)
        if tenant:
            qs = qs.filter(project__tenant=tenant)
        else:
            qs = qs.none()

        # Filter by project
        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        return qs.select_related('project', 'created_by_agent')


class ProjectContextView(APIView):
    """Get complete project context for agent prompts.

    GET /api/v1/projects/{id}/context/

    Returns all active decisions and file registry formatted
    for use in agent prompts.
    """

    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get(self, request, project_id):
        from django.shortcuts import get_object_or_404

        project = get_object_or_404(Project, pk=project_id)

        # Get active decisions
        decisions = ProjectDecision.objects.filter(
            project=project,
            is_active=True,
        ).select_related('made_by_agent').order_by('category', 'key')

        # Get file registry
        file_registry = ProjectFileRegistry.objects.filter(
            project=project,
        ).order_by('file_path')

        # Generate context for prompt (similar to AgentScope's get_context_for_prompt)
        context_lines = ["## 项目记忆 (Project Memory)", ""]

        if decisions.exists():
            context_lines.append(
                "以下是本项目已确定的技术决策和约束，**请务必遵循这些决策**，"
                "不要引入冲突的技术栈或库。"
            )
            context_lines.append("")

            # Group by category
            categories = {
                'tech_stack': "### 技术栈",
                'architecture': "### 架构决策",
                'api_design': "### API 设计",
                'component': "### 组件设计",
                'dependency': "### 依赖包",
                'constraint': "### 约束条件",
                'file_structure': "### 文件结构",
                'tooling': "### 开发工具",
            }

            for cat_key, header in categories.items():
                cat_decisions = [d for d in decisions if d.category == cat_key]
                if cat_decisions:
                    context_lines.append(header)
                    for d in cat_decisions:
                        context_lines.append(f"- **{d.key}**: {d.value}")
                        if d.description:
                            context_lines.append(f"  - {d.description}")
                    context_lines.append("")

            # Add file registry
            if file_registry.exists() and file_registry.count() <= 30:
                context_lines.append("### 已创建的文件")
                for f in file_registry:
                    context_lines.append(f"- `{f.file_path}`: {f.description}")
                context_lines.append("")
        else:
            context_lines.append("这是一个新项目，尚未做出任何技术决策。")
            context_lines.append("")

        context_for_prompt = "\n".join(context_lines)

        return Response({
            'decisions': ProjectDecisionListSerializer(decisions, many=True).data,
            'file_registry': ProjectFileRegistrySerializer(file_registry, many=True).data,
            'context_for_prompt': context_for_prompt,
        })


# ============ User Assistant Endpoints ============


class UserAssistantView(APIView):
    """API view for managing the current user's AA (Assistant Agent).

    Each user has exactly one AA that persists across all projects.
    The AA has its own memory and knowledge base, isolated from other users.

    Endpoints:
        GET /api/v1/assistant/ - Get current user's AA
        PUT /api/v1/assistant/ - Update AA configuration
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Get current user's assistant",
        description="Get the AA (Assistant Agent) for the currently authenticated user.",
        tags=["User Assistant"],
        responses={200: UserAssistantSerializer},
    )
    def get(self, request):
        """Get the current user's assistant."""
        assistant, created = UserAssistant.objects.get_or_create(user=request.user)
        if created:
            assistant.knowledge_collection = assistant.get_knowledge_collection_name()
            assistant.save(update_fields=['knowledge_collection'])

        serializer = UserAssistantSerializer(assistant)
        return Response(serializer.data)

    @extend_schema(
        summary="Update current user's assistant",
        description="Update the AA configuration (name, system_prompt, preferences).",
        tags=["User Assistant"],
        request=UserAssistantUpdateSerializer,
        responses={200: UserAssistantSerializer},
    )
    def put(self, request):
        """Update the current user's assistant."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        serializer = UserAssistantUpdateSerializer(assistant, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(UserAssistantSerializer(assistant).data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserAssistantMemoryView(APIView):
    """API view for managing user assistant memory.

    Endpoints:
        GET /api/v1/assistant/memory/ - Get conversation history
        POST /api/v1/assistant/memory/ - Add a memory entry
        DELETE /api/v1/assistant/memory/ - Clear memory (with filters)
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Get assistant memory",
        description="""
        Get conversation history and knowledge entries for the user's AA.

        Query parameters:
        - entry_type: Filter by type (conversation, summary, fact)
        - session_id: Filter by session ID
        - limit: Maximum entries to return (default: 100)
        - offset: Number of entries to skip
        """,
        tags=["User Assistant"],
        responses={200: AssistantMemoryListSerializer},
    )
    def get(self, request):
        """Get assistant memory entries."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        queryset = AssistantMemoryEntry.objects.filter(user_assistant=assistant)

        # Apply filters
        entry_type = request.query_params.get('entry_type')
        if entry_type:
            queryset = queryset.filter(entry_type=entry_type)

        session_id = request.query_params.get('session_id')
        if session_id:
            queryset = queryset.filter(session_id=session_id)

        # Pagination
        total_count = queryset.count()
        limit = int(request.query_params.get('limit', 100))
        offset = int(request.query_params.get('offset', 0))
        entries = queryset.order_by('-created_at')[offset:offset + limit]

        return Response({
            'total_count': total_count,
            'entries': AssistantMemoryEntrySerializer(entries, many=True).data,
        })

    @extend_schema(
        summary="Add memory entry",
        description="Add a new memory entry (conversation message or fact).",
        tags=["User Assistant"],
        request=AssistantMemoryEntrySerializer,
        responses={201: AssistantMemoryEntrySerializer},
    )
    def post(self, request):
        """Add a new memory entry."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        serializer = AssistantMemoryEntrySerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(user_assistant=assistant)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        summary="Clear memory",
        description="""
        Clear memory entries for the user's AA.

        Query parameters:
        - session_id: Only clear entries from this session
        - entry_type: Only clear entries of this type
        - all: Set to 'true' to clear all entries (requires confirmation)
        """,
        tags=["User Assistant"],
        responses={200: {"type": "object", "properties": {"deleted_count": {"type": "integer"}}}},
    )
    def delete(self, request):
        """Clear memory entries."""
        assistant, _ = UserAssistant.objects.get_or_create(user=request.user)

        queryset = AssistantMemoryEntry.objects.filter(user_assistant=assistant)

        # Safety: require explicit 'all=true' or specific filters
        clear_all = request.query_params.get('all', 'false').lower() == 'true'
        session_id = request.query_params.get('session_id')
        entry_type = request.query_params.get('entry_type')

        if not clear_all and not session_id and not entry_type:
            return Response(
                {'error': 'Must specify session_id, entry_type, or all=true'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if session_id:
            queryset = queryset.filter(session_id=session_id)
        if entry_type:
            queryset = queryset.filter(entry_type=entry_type)

        deleted_count, _ = queryset.delete()
        return Response({'deleted_count': deleted_count})


# ============ Design Session Endpoints ============


@extend_schema_view(
    list=extend_schema(summary="List design sessions", tags=["Design"]),
    retrieve=extend_schema(summary="Get design session details", tags=["Design"]),
    create=extend_schema(summary="Create a design session", tags=["Design"]),
    update=extend_schema(summary="Update a design session", tags=["Design"]),
    partial_update=extend_schema(
        summary="Partially update a design session", tags=["Design"]
    ),
    destroy=extend_schema(summary="Delete a design session", tags=["Design"]),
)
class DesignSessionViewSet(TenantQuerySetMixin, viewsets.ModelViewSet):
    """ViewSet for DesignSession CRUD operations.

    Tenant-isolated through tenant relationship.

    Endpoints:
        GET /api/v1/design/sessions/                    - List sessions
        GET /api/v1/design/sessions/{id}/               - Get session details
        POST /api/v1/design/sessions/                   - Create session
        GET /api/v1/design/sessions/{id}/stream/        - SSE stream (via sse_view)
        POST /api/v1/design/sessions/{id}/apply-op/     - Apply single operation
    """

    queryset = DesignSession.objects.all()
    permission_classes = [permissions.IsAuthenticated]
    filterset_fields = ["project", "conversation", "status"]

    def get_serializer_class(self):
        if self.action == "list":
            return DesignSessionListSerializer
        if self.action == "create":
            return DesignSessionCreateSerializer
        return DesignSessionSerializer

    def get_queryset(self):
        qs = super().get_queryset()

        # Filter by tenant
        tenant = getattr(self.request, "tenant", None)
        if tenant:
            qs = qs.filter(tenant=tenant)
        else:
            qs = qs.none()

        return qs.select_related("conversation", "project")

    def perform_create(self, serializer):
        """Set tenant on create."""
        tenant = getattr(self.request, "tenant", None)
        serializer.save(tenant=tenant)

    @extend_schema(
        summary="Apply design operation",
        description="""
        Apply a single design operation to the session.

        Operations are in JSON Lines format:
        - page_start: {"event":"page_start","page":{"id":"p1","name":"Page",...}}
        - element add: {"event":"element","op":"add","element":{...}}
        - element update: {"event":"element","op":"update","elementId":"e1","changes":{...}}
        - element delete: {"event":"element","op":"delete","elementId":"e1"}
        - page_end: {"event":"page_end","pageId":"p1"}
        - done: {"event":"done"}
        """,
        tags=["Design"],
        request=DesignOperationSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "version": {"type": "integer"},
                    "error": {"type": "string"},
                },
            }
        },
    )
    @action(detail=True, methods=["post"], url_path="apply-op")
    def apply_operation(self, request, pk=None):
        """Apply a single design operation."""
        from .services.design.state_manager import DesignStateManager

        session = self.get_object()

        # Validate operation
        serializer = DesignOperationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        # Apply operation
        manager = DesignStateManager(session)
        result = manager.apply_operation(request.data)

        if not result.success:
            return Response(
                {"success": False, "error": result.error, "version": session.version},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Save state
        manager.save()

        # Publish SSE event
        from observability.pubsub import publish_design_operation

        tenant = getattr(request, "tenant", None)
        if tenant:
            publish_design_operation(
                design_session_id=str(session.id),
                tenant_id=str(tenant.id),
                operation=request.data,
                version=session.version,
                project_id=str(session.project_id) if session.project_id else None,
            )

        return Response({"success": True, "version": session.version})

    @extend_schema(
        summary="Get current design state",
        description="Get the current design state JSON for the session.",
        tags=["Design"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "version": {"type": "integer"},
                    "state": {
                        "type": "object",
                        "properties": {
                            "pages": {"type": "array"},
                            "elements": {"type": "object"},
                        },
                    },
                },
            }
        },
    )
    @action(detail=True, methods=["get"], url_path="state")
    def get_state(self, request, pk=None):
        """Get the current design state."""
        session = self.get_object()
        return Response(
            {
                "session_id": str(session.id),
                "version": session.version,
                "state": session.current_state or {"pages": [], "elements": {}},
            }
        )

    @extend_schema(
        summary="Generate EPGZ file",
        description="Generate the Pencil EPGZ file from current design state.",
        tags=["Design"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "epgz_url": {"type": "string"},
                    "error": {"type": "string"},
                },
            }
        },
    )
    @action(detail=True, methods=["post"], url_path="generate-epgz")
    def generate_epgz(self, request, pk=None):
        """Generate EPGZ file and upload to S3."""
        from .services.design.pencil_generator import PencilGenerator
        from .services.s3_upload import upload_bytes_to_s3

        session = self.get_object()

        try:
            # Generate EPGZ
            generator = PencilGenerator()
            epgz_bytes = generator.generate_epgz(session.current_state or {})

            # Upload to S3
            s3_key = f"designs/{session.project_id}/{session.id}.epgz"
            url = upload_bytes_to_s3(
                epgz_bytes,
                s3_key,
                content_type="application/gzip",
            )

            if url:
                session.epgz_s3_key = s3_key
                session.epgz_url = url
                session.save(update_fields=["epgz_s3_key", "epgz_url", "updated_at"])

                return Response({"success": True, "epgz_url": url})
            else:
                return Response(
                    {"success": False, "error": "Failed to upload to S3"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        except Exception as e:
            return Response(
                {"success": False, "error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ============ Ticket Endpoints ============


class TicketViewSet(viewsets.GenericViewSet):
    """ViewSet for user feedback tickets.

    Provides ticket creation with presigned S3 upload URL
    and upload confirmation.

    Endpoints:
        POST /api/v1/tickets/                       - Create ticket + get presigned URL
        POST /api/v1/tickets/{id}/confirm-upload/    - Confirm upload completed
    """

    queryset = Ticket.objects.all()
    serializer_class = TicketSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'pk'

    @extend_schema(
        summary="Create ticket and get presigned upload URL",
        tags=["Tickets"],
        request=TicketCreateSerializer,
        responses={
            201: {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string"},
                    "upload_url": {"type": "string"},
                    "s3_key": {"type": "string"},
                },
            }
        },
    )
    def create(self, request):
        """Create a feedback ticket and return presigned URL for screenshot upload."""
        from .services.s3_upload import (
            generate_ticket_key,
            generate_presigned_upload_url,
        )

        serializer = TicketCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        # Create ticket record
        ticket = Ticket.objects.create(
            user=request.user,
            description=data.get('description', ''),
            metadata=data.get('metadata', {}),
        )

        # Generate S3 key and presigned URL
        s3_key = generate_ticket_key(
            user_id=request.user.id,
            ticket_id=str(ticket.id),
            filename=data['filename'],
        )
        upload_url = generate_presigned_upload_url(s3_key, data['content_type'])

        if not upload_url:
            ticket.delete()
            return Response(
                {"error": "Failed to generate upload URL. S3 may not be configured."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Save s3_key to ticket
        ticket.s3_key = s3_key
        ticket.save(update_fields=['s3_key'])

        return Response(
            {
                "ticket_id": str(ticket.id),
                "upload_url": upload_url,
                "s3_key": s3_key,
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        summary="Confirm ticket screenshot upload",
        tags=["Tickets"],
        responses={
            200: {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string"},
                    "file_url": {"type": "string"},
                    "status": {"type": "string"},
                },
            }
        },
    )
    @action(detail=True, methods=["post"], url_path="confirm-upload")
    def confirm_upload(self, request, pk=None):
        """Confirm that screenshot upload to S3 has completed."""
        from .services.s3_upload import check_file_exists, get_file_url

        try:
            ticket = Ticket.objects.get(pk=pk, user=request.user)
        except Ticket.DoesNotExist:
            return Response(
                {"error": "Ticket not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not ticket.s3_key:
            return Response(
                {"error": "No upload pending for this ticket"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Verify file exists in S3
        if not check_file_exists(ticket.s3_key):
            return Response(
                {"error": "File not found in S3. Upload may have failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Update ticket with file URL and status
        file_url = get_file_url(ticket.s3_key) or ''
        ticket.file_url = file_url
        ticket.status = Ticket.Status.UPLOADED
        ticket.save(update_fields=['file_url', 'status', 'updated_at'])

        return Response({
            "ticket_id": str(ticket.id),
            "file_url": file_url,
            "status": ticket.status,
        })
