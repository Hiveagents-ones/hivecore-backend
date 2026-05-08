"""
Django Admin configuration for HiveCore API models.
"""

from django.contrib import admin

from .models import (
    Agent,
    AgentCollaboration,
    AgentTaskItem,
    AgentThinking,
    Conversation,
    DeliveryStandard,
    Department,
    File,
    Folder,
    LLMConfig,
    LLMProfile,
    Message,
    Project,
    Requirement,
    Task,
    TeamMember,
)


@admin.register(Agent)
class AgentAdmin(admin.ModelAdmin):
    list_display = ["agent_no", "name", "duty", "cost_per_min", "created_at"]
    search_fields = ["name", "agent_no", "duty"]
    list_filter = ["created_at"]


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = [
        "name", "status", "member_count", "progress", "total_cost",
        "llm_active_profile", "created_at",
    ]
    search_fields = ["name", "description"]
    list_filter = ["status", "created_at"]
    fieldsets = (
        (None, {"fields": ("tenant", "name", "description", "status", "phase")}),
        ("Team & Progress", {
            "fields": (
                "member_count", "run_time", "credits_usage", "total_cost",
                "progress",
            ),
        }),
        ("LLM Provider Override", {
            "fields": ("llm_config",),
            "description": (
                "sandbox-llm 切换配置。支持单 profile 或多 profile 格式 "
                "(见字段 help_text)。空值走 AWS Secret / .env fallback。"
                "Acceptance 独立。改动立即生效,无需重启 celery。"
            ),
        }),
        ("Deliverable", {
            "fields": ("artifact_type", "deployment_topology", "deliverables"),
            "classes": ("collapse",),
        }),
    )
    readonly_fields = ()

    def llm_active_profile(self, obj):
        """Return the name of the active LLM profile (or '(default)' if
        no override)."""
        cfg = getattr(obj, "llm_config", None) or {}
        if not isinstance(cfg, dict) or not cfg:
            return "(default)"
        if "profiles" in cfg:
            return cfg.get("active", "(profiles defined, none active)")
        # Single-profile shape — show model name as label
        return cfg.get("model", "(custom)")
    llm_active_profile.short_description = "LLM"


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = ["id", "title", "project", "created_at"]
    search_fields = ["title"]
    list_filter = ["created_at"]


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ["id", "conversation", "type", "content_preview", "created_at"]
    search_fields = ["content"]
    list_filter = ["type", "created_at"]

    def content_preview(self, obj):
        return obj.content[:50] + "..." if len(obj.content) > 50 else obj.content
    content_preview.short_description = "Content"


@admin.register(Requirement)
class RequirementAdmin(admin.ModelAdmin):
    list_display = ["id", "conversation", "type", "content_preview", "created_at"]
    search_fields = ["content"]
    list_filter = ["type", "created_at"]

    def content_preview(self, obj):
        return obj.content[:50] + "..." if len(obj.content) > 50 else obj.content
    content_preview.short_description = "Content"


@admin.register(DeliveryStandard)
class DeliveryStandardAdmin(admin.ModelAdmin):
    list_display = ["id", "requirement", "content_preview", "order"]
    search_fields = ["content"]
    list_filter = ["requirement"]

    def content_preview(self, obj):
        return obj.content[:50] + "..." if len(obj.content) > 50 else obj.content
    content_preview.short_description = "Content"


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ["id", "project", "name", "description", "created_at"]
    search_fields = ["name", "description"]
    list_filter = ["project", "created_at"]
    filter_horizontal = ["requirements"]


@admin.register(TeamMember)
class TeamMemberAdmin(admin.ModelAdmin):
    list_display = ["id", "project", "agent", "role", "department", "is_dept_manager", "is_qa", "joined_at"]
    search_fields = ["role"]
    list_filter = ["project", "department", "is_dept_manager", "is_qa", "joined_at"]


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ["title", "project", "agent", "agent_type", "status", "progress", "cost", "created_at"]
    search_fields = ["title"]
    list_filter = ["status", "agent_type", "project", "created_at"]


@admin.register(AgentThinking)
class AgentThinkingAdmin(admin.ModelAdmin):
    list_display = ["id", "agent", "project", "content_preview", "created_at"]
    search_fields = ["content"]
    list_filter = ["agent", "project", "created_at"]

    def content_preview(self, obj):
        return obj.content[:80] + "..." if len(obj.content) > 80 else obj.content
    content_preview.short_description = "Content"


@admin.register(AgentTaskItem)
class AgentTaskItemAdmin(admin.ModelAdmin):
    list_display = ["id", "agent", "project", "category", "content_preview", "is_checked", "order"]
    search_fields = ["content", "category"]
    list_filter = ["agent", "project", "category", "is_checked"]

    def content_preview(self, obj):
        return obj.content[:50] + "..." if len(obj.content) > 50 else obj.content
    content_preview.short_description = "Content"


@admin.register(AgentCollaboration)
class AgentCollaborationAdmin(admin.ModelAdmin):
    list_display = ["id", "agent", "project", "direction", "from_agent", "to_agent", "content_preview", "created_at"]
    search_fields = ["content"]
    list_filter = ["agent", "project", "direction", "created_at"]

    def content_preview(self, obj):
        return obj.content[:50] + "..." if len(obj.content) > 50 else obj.content
    content_preview.short_description = "Content"


@admin.register(Folder)
class FolderAdmin(admin.ModelAdmin):
    list_display = ["id", "name", "project", "parent", "created_at"]
    search_fields = ["name"]
    list_filter = ["project", "created_at"]


@admin.register(File)
class FileAdmin(admin.ModelAdmin):
    list_display = ["id", "name", "project", "folder", "file_type", "size", "created_at"]
    search_fields = ["name", "description"]
    list_filter = ["project", "file_type", "created_at"]


@admin.register(LLMProfile)
class LLMProfileAdmin(admin.ModelAdmin):
    list_display = ["name", "provider", "default_model_id", "base_url", "updated_at"]
    list_filter = ["provider"]
    search_fields = ["name", "provider", "base_url"]
    readonly_fields = [
        "created_at", "updated_at",
        "api_key_encrypted", "auth_token_encrypted",
    ]
    fieldsets = (
        (None, {"fields": ("name", "provider", "description")}),
        ("Endpoint", {"fields": ("base_url", "default_model_id")}),
        (
            "Secrets (encrypted, edit via React admin)",
            {"fields": ("api_key_encrypted", "auth_token_encrypted")},
        ),
        ("Extra", {"fields": ("extra",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )


@admin.register(LLMConfig)
class LLMConfigAdmin(admin.ModelAdmin):
    list_display = ["purpose", "profile", "provider", "model_id", "is_active", "updated_at"]
    list_filter = ["purpose", "profile", "provider", "is_active"]
    search_fields = ["purpose", "model_id", "base_url"]
    readonly_fields = [
        "created_at", "updated_at",
        "api_key_encrypted", "auth_token_encrypted",
    ]
    fieldsets = (
        (None, {"fields": ("purpose", "profile", "is_active", "description")}),
        ("Per-row overrides", {"fields": ("provider", "base_url", "model_id")}),
        (
            "Per-row secrets (encrypted, edit via React admin)",
            {"fields": ("api_key_encrypted", "auth_token_encrypted")},
        ),
        ("Extra", {"fields": ("extra",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )
