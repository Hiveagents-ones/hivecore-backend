from django.contrib import admin, messages
from .models import (
    AgentSelectionDecision,
    BundleRelease,
    ExecutionArtifact,
    ExecutionLog,
    ExecutionProgress,
    ExecutionRound,
    SkillRelease,
)


@admin.register(ExecutionRound)
class ExecutionRoundAdmin(admin.ModelAdmin):
    list_display = ['id', 'project', 'round_number', 'status', 'bundle_version', 'started_at', 'completed_at', 'total_tokens']
    list_filter = ['status', 'bundle_version', 'created_at']
    search_fields = ['project__name', 'celery_task_id', 'bundle_version']
    readonly_fields = ['id', 'created_at', 'updated_at']
    ordering = ['-created_at']


@admin.register(BundleRelease)
class BundleReleaseAdmin(admin.ModelAdmin):
    list_display = ['version', 'tier', 'is_current', 'url', 'updated_at']
    list_filter = ['tier', 'is_current']
    search_fields = ['version', 'url']
    readonly_fields = ['created_at', 'updated_at']
    actions = ['promote_to_production', 'retire']

    @admin.action(description='Promote selected to production (is_current=True)')
    def promote_to_production(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(
                request,
                'Select exactly one bundle to promote.',
                level=messages.ERROR,
            )
            return
        release = queryset.first()
        release.promote(BundleRelease.Tier.PRODUCTION)
        self.message_user(
            request,
            f'{release.version} is now the current production bundle.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Retire selected (tier=retired, is_current=False)')
    def retire(self, request, queryset):
        queryset.update(tier=BundleRelease.Tier.RETIRED, is_current=False)
        self.message_user(
            request,
            f'Retired {queryset.count()} bundle(s).',
            level=messages.SUCCESS,
        )


@admin.register(SkillRelease)
class SkillReleaseAdmin(admin.ModelAdmin):
    list_display = ['name', 'version', 'tier', 'hivecore_type', 'hivecore_tier', 'is_current', 'created_at']
    list_filter = ['tier', 'is_current', 'hivecore_type', 'hivecore_tier']
    search_fields = ['name', 'version', 'description']
    readonly_fields = ['created_at', 'updated_at']
    actions = ['promote_to_production', 'retire']

    @admin.action(description='Promote selected to production (is_current=True)')
    def promote_to_production(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(
                request,
                'Select exactly one skill release to promote.',
                level=messages.ERROR,
            )
            return
        release = queryset.first()
        release.promote(SkillRelease.Tier.PRODUCTION)
        self.message_user(
            request,
            f'{release.name}@{release.version} is now the current production skill.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Retire selected (tier=retired, is_current=False)')
    def retire(self, request, queryset):
        queryset.update(tier=SkillRelease.Tier.RETIRED, is_current=False)
        self.message_user(
            request,
            f'Retired {queryset.count()} skill release(s).',
            level=messages.SUCCESS,
        )


@admin.register(AgentSelectionDecision)
class AgentSelectionDecisionAdmin(admin.ModelAdmin):
    list_display = ['id', 'execution_round', 'agent', 'total_score', 'role_assigned', 'selection_order']
    list_filter = ['created_at']
    search_fields = ['agent__name', 'role_assigned']
    ordering = ['-created_at']


@admin.register(ExecutionArtifact)
class ExecutionArtifactAdmin(admin.ModelAdmin):
    list_display = ['id', 'execution_round', 'artifact_type', 'file_path', 'size_bytes', 'created_at']
    list_filter = ['artifact_type', 'created_at']
    search_fields = ['file_path', 'file_name']
    ordering = ['-created_at']


@admin.register(ExecutionLog)
class ExecutionLogAdmin(admin.ModelAdmin):
    list_display = ['id', 'execution_round', 'level', 'message_preview', 'source', 'timestamp']
    list_filter = ['level', 'timestamp']
    search_fields = ['message', 'source']
    ordering = ['-timestamp']

    def message_preview(self, obj):
        return obj.message[:50] + '...' if len(obj.message) > 50 else obj.message
    message_preview.short_description = 'Message'


@admin.register(ExecutionProgress)
class ExecutionProgressAdmin(admin.ModelAdmin):
    list_display = ['execution_round', 'current_phase', 'current_agent', 'progress_percent', 'updated_at']
    search_fields = ['execution_round__project__name']
    ordering = ['-updated_at']
