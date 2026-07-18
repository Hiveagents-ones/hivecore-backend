"""Tests for ExecutionArtifact change metadata fields (git diff pipeline)."""
import pytest
from unittest.mock import patch
from rest_framework.test import APIClient
from api.models import Project
from api.views import ProjectViewSetExtended
from execution.models import ExecutionRound, ExecutionArtifact


@pytest.fixture()
def round_(db):
    from tenants.models import Tenant
    t = Tenant.objects.create(name="t", slug="artifact-meta-t")
    p = Project.objects.create(name="p", tenant=t)
    return ExecutionRound.objects.create(tenant=t, project=p, round_number=1, requirement_text="r")


@pytest.fixture()
def client_all_projects():
    """APIClient with tenant filtering bypassed (pattern from tests/project_lifecycle_endpoint_test.py)."""
    with patch.object(
        ProjectViewSetExtended, "get_queryset", lambda self: Project.objects.all()
    ):
        yield APIClient()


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


@pytest.mark.django_db
def test_file_tree_endpoint_includes_change_metadata(client_all_projects, round_):
    """Test that project file-tree endpoint includes artifact change metadata fields."""
    from tenants.models import Tenant

    # Create a project and execution round
    project = round_.project

    # Create artifacts with change metadata
    # Use files with nested paths (will be in artifact_folders)
    a1 = ExecutionArtifact.objects.create(
        tenant=round_.tenant, execution_round=round_,
        file_path="src/Menu.tsx", file_name="Menu.tsx",
        change_type="added", additions=5, deletions=0, author_agent_name="前端 Agent",
    )
    a2 = ExecutionArtifact.objects.create(
        tenant=round_.tenant, execution_round=round_,
        file_path="api/handlers.py", file_name="handlers.py",
        change_type="modified", additions=12, deletions=3, author_agent_name="后端 Agent",
    )
    # Also create a root-level file
    a3 = ExecutionArtifact.objects.create(
        tenant=round_.tenant, execution_round=round_,
        file_path="README.md", file_name="README.md",
        change_type="added", additions=10, deletions=0, author_agent_name="文档 Agent",
    )

    # Call the file-tree endpoint
    resp = client_all_projects.get(f"/api/v1/projects/{project.id}/file-tree/")
    assert resp.status_code == 200
    body = resp.json()

    # Verify artifact_files contains root-level artifact with change metadata
    assert len(body["artifact_files"]) >= 1

    # Find README.md in artifact_files (root-level file)
    readme_file = next((f for f in body["artifact_files"] if f["file_path"] == "README.md"), None)
    assert readme_file is not None
    assert readme_file["change_type"] == "added"
    assert readme_file["additions"] == 10
    assert readme_file["deletions"] == 0
    assert readme_file["author_agent_name"] == "文档 Agent"

    # Verify artifact_folders contain artifacts with nested paths and change metadata
    assert len(body["artifact_folders"]) >= 2

    # Check src folder
    src_folder = next((f for f in body["artifact_folders"] if f["name"] == "src"), None)
    assert src_folder is not None
    menu_file = next((f for f in src_folder["files"] if f["name"] == "Menu.tsx"), None)
    assert menu_file is not None
    assert menu_file["change_type"] == "added"
    assert menu_file["additions"] == 5
    assert menu_file["deletions"] == 0
    assert menu_file["author_agent_name"] == "前端 Agent"

    # Check api folder
    api_folder = next((f for f in body["artifact_folders"] if f["name"] == "api"), None)
    assert api_folder is not None
    handlers_file = next((f for f in api_folder["files"] if f["name"] == "handlers.py"), None)
    assert handlers_file is not None
    assert handlers_file["change_type"] == "modified"
    assert handlers_file["additions"] == 12
    assert handlers_file["deletions"] == 3
    assert handlers_file["author_agent_name"] == "后端 Agent"
