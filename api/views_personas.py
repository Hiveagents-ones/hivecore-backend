"""Read-only PersonaProfile catalog viewset (Phase B Task 3).

POST/PUT/PATCH/DELETE are intentionally not exposed in this phase —
persona authoring happens via admin or seed migration. A future wizard
endpoint may add create at a separate path.
"""
from rest_framework import permissions, viewsets

from execution.models import PersonaProfile

from .serializers_personas import PersonaProfileSerializer


class PersonaProfileViewSet(viewsets.ReadOnlyModelViewSet):
    """GET /api/v1/personas/ list + GET /api/v1/personas/{id}/ detail."""

    serializer_class = PersonaProfileSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = 'persona_id'

    def get_queryset(self):
        return PersonaProfile.objects.filter(is_active=True).order_by('persona_id')
