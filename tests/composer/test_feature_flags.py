from __future__ import annotations

from orchestration.composer.feature_flags import (
    composer_backed_template_enabled,
    composer_backed_teamselect_enabled,
)


def test_flags_off_by_default(monkeypatch):
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    monkeypatch.delenv("COMPOSER_BACKED_TEAMSELECT", raising=False)
    assert composer_backed_template_enabled(project_id="any") is False
    assert composer_backed_teamselect_enabled(project_id="any") is False


def test_global_env_enables(monkeypatch):
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE", "true")
    assert composer_backed_template_enabled(project_id="any") is True


def test_per_project_allowlist(monkeypatch):
    monkeypatch.delenv("COMPOSER_BACKED_TEMPLATE", raising=False)
    monkeypatch.setenv("COMPOSER_BACKED_TEMPLATE_PROJECTS", "p1,p2")
    assert composer_backed_template_enabled(project_id="p1") is True
    assert composer_backed_template_enabled(project_id="p2") is True
    assert composer_backed_template_enabled(project_id="p3") is False
