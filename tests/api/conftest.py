"""Shared fixtures for tests/api/.

Sets DJANGO_SETTINGS_MODULE before pytest-django initialises so the
session-scoped django_db_setup fixture can find the settings.  Individual
test files also call ``os.environ.setdefault`` for safety when run
standalone, but the conftest is the authoritative place for pytest sessions.
"""
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")
