from django.apps import AppConfig


class ExecutionConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'execution'
    verbose_name = 'Execution Management'

    def ready(self) -> None:  # noqa: D401
        """Import signal handlers on startup."""
        # Import for side effect: registers post_save/post_delete
        # handlers on PreviewSession.
        from . import signals  # noqa: F401
        # Import for side effect: registers the dispatch_scheduled_rounds
        # Celery Beat task.  Celery autodiscovery only pulls in each app's
        # ``tasks`` module, so this non-``tasks`` module must be imported
        # here for the beat entry (settings.CELERY_BEAT_SCHEDULE) to resolve.
        from . import scheduled_rounds  # noqa: F401
