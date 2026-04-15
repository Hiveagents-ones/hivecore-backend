from django.apps import AppConfig


class CoreConfig(AppConfig):
    """Core application for error codes and shared utilities."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'
