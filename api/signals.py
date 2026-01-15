"""
API signals for automatic model creation.
"""

from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_assistant(sender, instance, created, **kwargs):
    """Create UserAssistant when a new user is registered.

    Each user gets exactly one AA instance that persists across all projects.
    The knowledge collection name is auto-generated based on tenant and user ID.
    """
    if created:
        from api.models import UserAssistant

        # Create the assistant
        assistant = UserAssistant.objects.create(user=instance)

        # Auto-generate the knowledge collection name
        assistant.knowledge_collection = assistant.get_knowledge_collection_name()
        assistant.save(update_fields=['knowledge_collection'])
