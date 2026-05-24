"""
HiveCore API URL Configuration

Defines URL patterns for all API endpoints.
"""

from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    AcceptanceEventsView,
    AgentCollaborationViewSet,
    AgentTaskItemViewSet,
    AgentThinkingViewSet,
    AgentViewSetExtended,
    ConversationViewSet,
    CouplingEstimateView,
    DeliveryStandardViewSet,
    DesignSessionViewSet,
    FileViewSet,
    FolderViewSet,
    MessageViewSet,
    NotificationViewSet,
    ProjectContextView,
    ProjectDecisionViewSet,
    ProjectFileRegistryViewSet,
    ProjectViewSetExtended,
    RequirementViewSet,
    TaskViewSet,
    TeamMemberViewSet,
    TicketViewSet,
    UserAssistantMemoryView,
    UserAssistantView,
)
from .views_creator_dashboard import CreatorDashboardViewSet
from .views_push_subscriptions import PushSubscriptionViewSet
from .views_skill_assembly import SkillAssemblyViewSet
from .views_skill_creator import SkillCreatorViewSet
from .views_skill_grants import ProjectSkillGrantViewSet
from .views_skill_proposal import SkillProposalViewSet
from .views_skill_wizard import SkillCreatorSessionViewSet
from .views_skill_invocations import SkillInvocationView
from .views_skill_test_runs import SkillTestRunResultView
from .views_personas import PersonaProfileViewSet
from .views_skills import SkillCatalogViewSet
from .views_skills_preview import SkillEvalAndPreviewView

router = DefaultRouter()
# Core resources
router.register(r"agents", AgentViewSetExtended, basename="agent")
router.register(r"projects", ProjectViewSetExtended, basename="project")
router.register(r"conversations", ConversationViewSet, basename="conversation")
router.register(r"messages", MessageViewSet, basename="message")
router.register(r"requirements", RequirementViewSet, basename="requirement")
router.register(
    r"delivery-standards", DeliveryStandardViewSet, basename="delivery-standard"
)
router.register(r"team-members", TeamMemberViewSet, basename="team-member")
router.register(r"tasks", TaskViewSet, basename="task")

# Agent detail panel resources
router.register(r"agent-thinkings", AgentThinkingViewSet, basename="agent-thinking")
router.register(r"agent-task-items", AgentTaskItemViewSet, basename="agent-task-item")
router.register(
    r"agent-collaborations", AgentCollaborationViewSet, basename="agent-collaboration"
)

# File management resources
router.register(r"folders", FolderViewSet, basename="folder")
router.register(r"files", FileViewSet, basename="file")

# Project decisions and file registry
router.register(r"decisions", ProjectDecisionViewSet, basename="decision")
router.register(r"file-registry", ProjectFileRegistryViewSet, basename="file-registry")

# Design sessions
router.register(r"design/sessions", DesignSessionViewSet, basename="design-session")

# Tickets
router.register(r"tickets", TicketViewSet, basename="ticket")

# Notifications
router.register(r"notifications", NotificationViewSet, basename="notification")

# Persona catalog (Phase B Task 3)
router.register(r"personas", PersonaProfileViewSet, basename="persona")

# Skill catalog (P-G.4)
router.register(r"skills", SkillCatalogViewSet, basename="skill-catalog")

# Web Push subscriptions (P-G.4 P4)
router.register(
    r"push-subscriptions",
    PushSubscriptionViewSet,
    basename="push-subscription",
)

# Skill Wizard sessions (Roadmap 阶段 2 G5 API 套 1)
router.register(
    r"skill-creator/sessions",
    SkillCreatorSessionViewSet,
    basename="skill-creator-session",
)

urlpatterns = [
    # Skill collection endpoint (P-G.5 Task 1).
    # MUST come before ``include(router.urls)`` -- the catalog viewset
    # registered on ``r"skills"`` is a ReadOnlyModelViewSet that would
    # otherwise claim ``POST /skills/`` and return 405. Django resolves
    # urlpatterns top-down by URL (not verb), so we map both GET and
    # POST here: GET delegates back to the catalog viewset's list logic
    # via :meth:`SkillCreatorViewSet.list`. ``GET /skills/<pk>/`` is
    # still served by the router-registered catalog viewset below.
    path(
        "skills/",
        SkillCreatorViewSet.as_view({"get": "list", "post": "create"}),
        name="skill-create",
    ),
    # PATCH attaches evaluation metadata to an existing release.
    # Used by the in-container post-create evaluation pipeline to
    # write test_run_summary / quality_score / preview_md / etc.
    path(
        "skills/by-name/<str:name>/evaluation/",
        SkillCreatorViewSet.as_view({"patch": "attach_evaluation"}),
        name="skill-attach-evaluation",
    ),
    path("", include(router.urls)),
    # Project context endpoint (for agent prompts)
    path("projects/<int:project_id>/context/", ProjectContextView.as_view(), name="project-context"),
    # User Assistant endpoints
    path("assistant/", UserAssistantView.as_view(), name="user-assistant"),
    path("assistant/memory/", UserAssistantMemoryView.as_view(), name="user-assistant-memory"),
    # Project coupling estimator (Tier prediction before agent dispatch)
    path("intent/coupling-estimate/", CouplingEstimateView.as_view(), name="coupling-estimate"),
]

# Acceptance events backfill (AcceptanceDrawer hydration).
# round_id is a str (UUID at runtime, but typed as str for URL matching
# flexibility; the view does not coerce it).
urlpatterns += [
    path(
        "rounds/<str:round_id>/acceptance-events/",
        AcceptanceEventsView.as_view(),
        name="acceptance-events",
    ),
]

# SkillProposal nested routes (P-G.4 Task 4).
# ExecutionRound.id is a UUID (see ``execution/models.py:28``); SkillProposal.id
# is the default AutoField (int).
urlpatterns += [
    path(
        "rounds/<uuid:round_id>/skill-proposals/",
        SkillProposalViewSet.as_view({"get": "list", "post": "create"}),
        name="round-skill-proposals",
    ),
    path(
        "rounds/<uuid:round_id>/skill-proposals/<int:pk>/decide/",
        SkillProposalViewSet.as_view({"post": "decide"}),
        name="round-skill-proposal-decide",
    ),
    path(
        "rounds/<uuid:round_id>/skill-proposals/decide-batch/",
        SkillProposalViewSet.as_view({"post": "decide_batch"}),
        name="round-skill-proposal-decide-batch",
    ),
]

# Project skill-grant listing (P-G.4 Phase A.1).
# Used by the ECI-side skill_proposal_builder to query already-granted
# skills via HTTP instead of importing Django ORM.
urlpatterns += [
    path(
        "projects/<int:project_id>/skill-grants/",
        ProjectSkillGrantViewSet.as_view({"get": "list"}),
        name="project-skill-grants",
    ),
]

# Skill Assembly API 套 4 (Roadmap §3.2 装配阶段).
# Three project-scoped POST actions that share the SkillAssemblyViewSet.
# Mounted explicitly (not via DefaultRouter) so they can keep the
# project-id-based URL shape used by the rest of project-scoped endpoints.
urlpatterns += [
    path(
        "projects/<int:pk>/recommend-skills/",
        SkillAssemblyViewSet.as_view({"post": "recommend"}),
        name="project-recommend-skills",
    ),
    path(
        "projects/<int:pk>/preview-assembly/",
        SkillAssemblyViewSet.as_view({"post": "preview"}),
        name="project-preview-assembly",
    ),
    path(
        "projects/<int:pk>/confirm-skills/",
        SkillAssemblyViewSet.as_view({"post": "confirm"}),
        name="project-confirm-skills",
    ),
]

# Creator Dashboard API 套 3 (Roadmap §3.3 创作者仪表盘).
# Flat /me/ paths instead of router-registered since these are
# user-scoped, not resource-scoped, and don't need DRF detail routes.
urlpatterns += [
    path(
        "me/authored-skills/",
        CreatorDashboardViewSet.as_view({"get": "authored_skills"}),
        name="me-authored-skills",
    ),
    path(
        "me/skill-adoption-curve/",
        CreatorDashboardViewSet.as_view({"get": "adoption_curve"}),
        name="me-skill-adoption-curve",
    ),
    path(
        "me/skill-failure-modes/",
        CreatorDashboardViewSet.as_view({"get": "failure_modes"}),
        name="me-skill-failure-modes",
    ),
    path(
        "me/dashboard-stats/",
        CreatorDashboardViewSet.as_view({"get": "dashboard_stats"}),
        name="me-dashboard-stats",
    ),
]

# Skill invocation reporting (P-G.5 Phase 2): sidecar Stop hook → backend.
# Authenticates with a one-shot HMAC token issued at round start.
urlpatterns += [
    path(
        "skill-invocations/",
        SkillInvocationView.as_view(),
        name="skill-invocations",
    ),
]

# Skill-test ECI result callback (Phase 2 G2): short-lived container POSTs
# run output here after ``claude --print`` finishes. Token is HMAC-bound to
# a single SkillTestRun.id. SkillTestRun.id is BigAutoField (int).
urlpatterns += [
    path(
        "skill-test-runs/<int:run_id>/result/",
        SkillTestRunResultView.as_view(),
        name="skill-test-run-result",
    ),
]

# ECI orchestrator entry point — fire-and-forget eval+preview pipeline
# (Phase D Task 16). Called by R4 stage after auto-skill creation.
urlpatterns += [
    path(
        "skills/<str:name>/eval-and-preview/",
        SkillEvalAndPreviewView.as_view(),
        name="skill-eval-and-preview",
    ),
]
