"""Unit tests for execution.models.SkillProposal/ProjectSkillGrant/PushSubscription (P-G.4 Task 2)."""
import pytest
from django.contrib.auth import get_user_model

from api.models import Project
from execution.models import (
    ExecutionRound,
    ProjectSkillGrant,
    PushSubscription,
    SkillProposal,
)
from tenants.models import Tenant

User = get_user_model()


@pytest.fixture
def setup_tenant_project_round(db):
    """Build a (tenant, user, project, execution_round) tuple.

    Note: deviates from the plan spec because
      * ``User`` is ``django.contrib.auth.models.User`` (no ``tenant`` kwarg —
        users are tied to tenants via ``tenants.models.TenantUser``).
      * ``Project`` has no ``owner`` field — only ``tenant`` + ``name``.
      * ``ExecutionRound`` uses ``requirement_text``, not ``prompt``.
    """
    tenant = Tenant.objects.create(name='t1', slug='t1')
    user = User.objects.create_user(
        username='u1', email='u1@x.com', password='pw',
    )
    project = Project.objects.create(name='p1', tenant=tenant)
    er = ExecutionRound.objects.create(
        project=project, tenant=tenant, requirement_text='do the thing',
    )
    return tenant, user, project, er


@pytest.mark.django_db
def test_skill_proposal_create_pending(setup_tenant_project_round):
    _, _, _, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(
        round=er,
        round_seq=0,
        proposed_skills=[
            {'name': 'django-orm-basics', 'est_cost_cny': '0.02',
             'requested_by_agents': ['backend-1']},
        ],
    )
    assert sp.status == SkillProposal.Status.PENDING
    assert sp.round_seq == 0
    assert sp.final_skills is None  # set by decide()
    assert sp.decided_at is None


@pytest.mark.django_db
def test_skill_proposal_decide_approves_with_final_skills(setup_tenant_project_round):
    _, user, _, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    sp.decide(final_skills=['skill-a', 'skill-b'], decided_by=user)
    sp.refresh_from_db()
    assert sp.status == SkillProposal.Status.APPROVED
    assert sp.final_skills == ['skill-a', 'skill-b']
    assert sp.decided_by_id == user.id
    assert sp.decided_at is not None


@pytest.mark.django_db
def test_skill_proposal_decide_empty_list_is_rejected(setup_tenant_project_round):
    _, user, _, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    sp.decide(final_skills=[], decided_by=user)
    sp.refresh_from_db()
    assert sp.status == SkillProposal.Status.REJECTED
    assert sp.final_skills == []


@pytest.mark.django_db
def test_project_skill_grant_unique_per_project_skill(setup_tenant_project_round):
    _, _, project, er = setup_tenant_project_round
    sp = SkillProposal.objects.create(round=er, round_seq=0, proposed_skills=[])
    ProjectSkillGrant.objects.create(
        project=project, skill_name='django-orm-basics', granted_by_proposal=sp,
    )
    # Same (project, skill_name) cannot be duplicated.
    with pytest.raises(Exception):
        ProjectSkillGrant.objects.create(
            project=project, skill_name='django-orm-basics', granted_by_proposal=sp,
        )


@pytest.mark.django_db
def test_push_subscription_create(setup_tenant_project_round):
    _, user, _, _ = setup_tenant_project_round
    ps = PushSubscription.objects.create(
        user=user,
        endpoint='https://fcm.googleapis.com/fcm/send/abc',
        p256dh_key='BEy...',
        auth_key='auth...',
    )
    assert ps.user_id == user.id
    assert ps.endpoint.startswith('https://')
