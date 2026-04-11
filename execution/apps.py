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
