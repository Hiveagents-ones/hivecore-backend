"""ProjectSkillGrant listing endpoint (P-G.4 Phase A.1).

Used by ``orchestration/composer/skill_proposal_builder.py`` inside the
ECI container, which has no Django setup and no ``execution`` app
package. Going via HTTP keeps the ECI-side builder free of ORM imports.

Returns ``{'granted_skill_names': [<name>, ...]}`` for a project the
caller's tenant owns. Optional ``?name=a&name=b`` filters to those
names; omit to list all grants on the project.

Kept in a sibling module (``views_skill_grants.py``) rather than added
to the 3.5k-line ``api/views.py`` -- same rationale as Tasks 3 / 4.
"""

from __future__ import annotations

from django.http import Http404
from rest_framework import permissions, viewsets
from rest_framework.response import Response

from api.models import Project
from execution.models import ProjectSkillGrant

from ._tenant_utils import resolve_tenant


class ProjectSkillGrantViewSet(viewsets.GenericViewSet):
    """List a project's approved-skill names (Phase A.1 hotfix).

    Source references:
      * :class:`execution.models.ProjectSkillGrant` -- ``execution/models.py:1507``.
      * :class:`api.models.Project` -- ``api/models.py``.
    """

    permission_classes = [permissions.IsAuthenticated]

    def list(self, request, project_id=None):
        """Return granted-skill names for ``project_id`` scoped to caller's tenant.

        Args:
            request:
                DRF request; ``request.user`` must be authenticated and
                their resolved tenant must own ``project_id``.
            project_id (`int`):
                The :class:`api.Project` primary key.

        Returns:
            :class:`rest_framework.response.Response`:
                ``{'granted_skill_names': [<name>, ...]}`` sorted asc.
        """
        tenant = resolve_tenant(request)
        if tenant is None:
            raise Http404('caller has no tenant association')
        project = Project.objects.filter(pk=project_id, tenant=tenant).first()
        if project is None:
            # Always 404 (never 403) to avoid leaking project existence
            # across tenant boundaries.
            raise Http404('project not found')
        names_filter = request.query_params.getlist('name')
        qs = ProjectSkillGrant.objects.filter(project=project)
        if names_filter:
            qs = qs.filter(skill_name__in=names_filter)
        granted = list(
            qs.values_list('skill_name', flat=True).order_by('skill_name'),
        )
        return Response({'granted_skill_names': granted})
