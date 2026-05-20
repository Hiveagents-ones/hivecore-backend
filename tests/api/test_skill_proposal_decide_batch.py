"""Tests for decide-batch action on SkillProposalViewSet (Wave 2 Task 5).

Endpoint: POST /api/v1/rounds/<round_id>/skill-proposals/decide-batch/
"""

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from api.models import Project
from execution.models import (
    ExecutionRound,
    ProjectSkillGrant,
    SkillProposal,
)
from tenants.models import Tenant, TenantUser

User = get_user_model()


@pytest.fixture
def tenant_ctx(db):
    """Set up tenant / user / project for decide-batch tests."""
    t = Tenant.objects.create(name='bt', slug='bt')
    u = User.objects.create_user(username='bu', email='bu@x.com', password='pw')
    TenantUser.objects.create(tenant=t, user=u, role='owner')
    p = Project.objects.create(name='bp', tenant=t)
    return t, u, p


@pytest.fixture
def exec_round(tenant_ctx):
    """A single ExecutionRound belonging to the tenant."""
    t, _u, p = tenant_ctx
    return ExecutionRound.objects.create(
        project=p, tenant=t, requirement_text='batch-test',
    )


@pytest.fixture
def authed_owner_client(tenant_ctx):
    """Authenticated APIClient for the tenant owner."""
    _t, u, _p = tenant_ctx
    client = APIClient()
    client.force_authenticate(user=u)
    return client, u


@pytest.fixture
def three_proposals(exec_round):
    """Three pending SkillProposal objects for the round."""
    proposals = []
    for i in range(3):
        proposals.append(
            SkillProposal.objects.create(
                round=exec_round,
                round_seq=i,
                proposed_skills=[{'name': f'skill-{i}'}],
            )
        )
    return proposals


@pytest.mark.django_db
def test_decide_batch_approves_multiple(authed_owner_client, exec_round, three_proposals):
    """3 pending proposals → batch approve → all 3 status=approved."""
    client, _user = authed_owner_client
    ids = [p.id for p in three_proposals]
    resp = client.post(
        f'/api/v1/rounds/{exec_round.id}/skill-proposals/decide-batch/',
        {'ids': ids, 'action': 'approve'},
        format='json',
    )
    assert resp.status_code == 200
    assert resp.data['decided'] == 3
    assert all(r['ok'] for r in resp.data['results'])
    for p in three_proposals:
        p.refresh_from_db()
        assert p.status == SkillProposal.Status.APPROVED


@pytest.mark.django_db
def test_decide_batch_partial_failure(authed_owner_client, exec_round, three_proposals):
    """If 1 of 3 is already decided, batch reports per-id ok=false but 200 OK."""
    from django.utils import timezone

    already = three_proposals[0]
    already.status = SkillProposal.Status.APPROVED
    already.final_skills = ['x']
    already.decided_at = timezone.now()
    already.save(update_fields=['status', 'final_skills', 'decided_at'])

    client, _ = authed_owner_client
    resp = client.post(
        f'/api/v1/rounds/{exec_round.id}/skill-proposals/decide-batch/',
        {'ids': [p.id for p in three_proposals], 'action': 'approve'},
        format='json',
    )
    assert resp.status_code == 200
    assert resp.data['decided'] == 3
    not_ok = [r for r in resp.data['results'] if not r['ok']]
    assert len(not_ok) == 1
    error_lower = not_ok[0]['error'].lower()
    assert 'already' in error_lower or 'decided' in error_lower


@pytest.mark.django_db
def test_decide_batch_rejects_action(authed_owner_client, exec_round, three_proposals):
    """reject action → final_skills=[] on each, status=rejected."""
    client, _ = authed_owner_client
    resp = client.post(
        f'/api/v1/rounds/{exec_round.id}/skill-proposals/decide-batch/',
        {'ids': [p.id for p in three_proposals], 'action': 'reject'},
        format='json',
    )
    assert resp.status_code == 200
    for p in three_proposals:
        p.refresh_from_db()
        assert p.status == SkillProposal.Status.REJECTED
