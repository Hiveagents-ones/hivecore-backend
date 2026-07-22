"""_save_delivery_artifacts maps git change metadata into ExecutionArtifact."""
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from api.models import Project
from execution.models import ExecutionRound, ExecutionArtifact
from execution.views import ExecutionRoundViewSet
from orchestration.tasks import _save_delivery_artifacts


@pytest.mark.django_db
def test_mapping_new_keys():
    from tenants.models import Tenant
    t = Tenant.objects.create(name="t", slug="map-t")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(tenant=t, project=p, round_number=1, requirement_text="r")
    _save_delivery_artifacts(er, [{
        "path": "src/Menu.tsx", "s3_key": "k", "size_bytes": 10, "content_hash": "h",
        "change_type": "added", "additions": 42, "deletions": 0, "author_agent_name": "前端 Agent",
    }])
    a = ExecutionArtifact.objects.get(execution_round=er, file_path="src/Menu.tsx")
    assert (a.change_type, a.additions, a.author_agent_name) == ("added", 42, "前端 Agent")


@pytest.mark.django_db
def test_mapping_missing_keys_defaults():
    from tenants.models import Tenant
    t = Tenant.objects.create(name="t", slug="map-t2")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(tenant=t, project=p, round_number=1, requirement_text="r")
    _save_delivery_artifacts(er, [{"path": "a.txt", "s3_key": "k", "size_bytes": 1, "content_hash": "h"}])
    assert ExecutionArtifact.objects.get(execution_round=er).change_type == ""


@pytest.mark.django_db
def test_patch_action_returns_text_when_key_present():
    from tenants.models import Tenant
    User = get_user_model()
    u = User.objects.create(username="u-patch", password="x")
    t = Tenant.objects.create(name="t", slug="patch-t")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1, requirement_text="r",
        ecs_context={"patch_s3_key": "deliveries/t/p/r/patch.diff"},
    )

    factory = APIRequestFactory()
    request = factory.get(f"/api/v1/execution/rounds/{er.id}/patch/")
    request.user = u
    request.tenant = t

    view = ExecutionRoundViewSet()
    drf_request = Request(request)
    drf_request.user = u
    drf_request.tenant = t
    view.request = drf_request
    view.kwargs = {"pk": str(er.id)}
    view.format_kwarg = None

    with mock.patch("execution.views._read_patch_text", return_value="diff --git a b"):
        response = view.patch(drf_request, pk=str(er.id))

    assert response.status_code == 200
    assert response.data == {"patch": "diff --git a b", "live": False}


def _make_patch_view(user, tenant, er):
    """Build an ExecutionRoundViewSet wired for a direct .patch() call."""
    factory = APIRequestFactory()
    request = factory.get(f"/api/v1/execution/rounds/{er.id}/patch/")
    request.user = user
    request.tenant = tenant
    view = ExecutionRoundViewSet()
    drf_request = Request(request)
    drf_request.user = user
    drf_request.tenant = tenant
    view.request = drf_request
    view.kwargs = {"pk": str(er.id)}
    view.format_kwarg = None
    return view, drf_request


@pytest.mark.django_db
def test_patch_action_falls_back_to_live_snapshot_when_no_final_key():
    from django.core.cache import cache
    from tenants.models import Tenant
    cache.clear()
    User = get_user_model()
    u = User.objects.create(username="u-patch-live", password="x")
    t = Tenant.objects.create(name="t", slug="patch-live-t")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1, requirement_text="r", status="running",
    )
    view, drf_request = _make_patch_view(u, t, er)

    with mock.patch(
        "execution.views._read_patch_text", return_value="live diff",
    ) as read_mock:
        response = view.patch(drf_request, pk=str(er.id))

    assert response.status_code == 200
    assert response.data == {"patch": "live diff", "live": True}
    read_mock.assert_called_once_with(
        f"deliveries/{t.id}/{p.id}/{er.id}/logs/round_patch_live.diff"
    )


@pytest.mark.django_db
def test_patch_action_live_snapshot_read_is_cached():
    from django.core.cache import cache
    from tenants.models import Tenant
    cache.clear()
    User = get_user_model()
    u = User.objects.create(username="u-patch-live2", password="x")
    t = Tenant.objects.create(name="t", slug="patch-live-t2")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1, requirement_text="r", status="running",
    )
    view, drf_request = _make_patch_view(u, t, er)

    with mock.patch(
        "execution.views._read_patch_text", return_value="live diff",
    ) as read_mock:
        first = view.patch(drf_request, pk=str(er.id))
        second = view.patch(drf_request, pk=str(er.id))

    assert first.status_code == second.status_code == 200
    assert second.data == {"patch": "live diff", "live": True}
    # Second call within the 15s window is served from cache — one OSS read.
    assert read_mock.call_count == 1


@pytest.mark.django_db
def test_patch_action_404_when_key_missing():
    from tenants.models import Tenant
    User = get_user_model()
    u = User.objects.create(username="u-patch2", password="x")
    t = Tenant.objects.create(name="t", slug="patch-t2")
    p = Project.objects.create(name="p", tenant=t)
    er = ExecutionRound.objects.create(
        tenant=t, project=p, round_number=1, requirement_text="r",
    )

    factory = APIRequestFactory()
    request = factory.get(f"/api/v1/execution/rounds/{er.id}/patch/")
    request.user = u
    request.tenant = t

    view = ExecutionRoundViewSet()
    drf_request = Request(request)
    drf_request.user = u
    drf_request.tenant = t
    view.request = drf_request
    view.kwargs = {"pk": str(er.id)}
    view.format_kwarg = None

    response = view.patch(drf_request, pk=str(er.id))

    assert response.status_code == 404
    assert response.data == {"detail": "no patch"}
