"""Tests for ExecutionArtifact change metadata fields (git diff pipeline)."""
import pytest
from api.models import Project
from execution.models import ExecutionRound, ExecutionArtifact


@pytest.fixture()
def round_(db):
    from tenants.models import Tenant
    t = Tenant.objects.create(name="t", slug="artifact-meta-t")
    p = Project.objects.create(name="p", tenant=t)
    return ExecutionRound.objects.create(tenant=t, project=p, round_number=1, requirement_text="r")


@pytest.mark.django_db
def test_change_metadata_fields_default_and_store(round_):
    a = ExecutionArtifact.objects.create(
        tenant=round_.tenant, execution_round=round_,
        file_path="src/Menu.tsx", file_name="Menu.tsx",
    )
    assert (a.change_type, a.additions, a.deletions, a.author_agent_name) == ("", 0, 0, "")
    a.change_type = "modified"; a.additions = 12; a.deletions = 3; a.author_agent_name = "前端 Agent"
    a.save()
    a.refresh_from_db()
    assert a.change_type == "modified" and a.additions == 12


@pytest.mark.django_db
def test_change_metadata_serialized_in_list_and_detail(round_):
    from execution.serializers import ExecutionArtifactListSerializer, ExecutionArtifactDetailSerializer

    a = ExecutionArtifact.objects.create(
        tenant=round_.tenant, execution_round=round_,
        file_path="src/Menu.tsx", file_name="Menu.tsx",
        change_type="added", additions=5, deletions=1, author_agent_name="前端 Agent",
    )
    list_data = ExecutionArtifactListSerializer(a).data
    detail_data = ExecutionArtifactDetailSerializer(a).data
    for data in (list_data, detail_data):
        assert data["change_type"] == "added"
        assert data["additions"] == 5
        assert data["deletions"] == 1
        assert data["author_agent_name"] == "前端 Agent"
