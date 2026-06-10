# -*- coding: utf-8 -*-
"""Unit tests for execution._preview_guard.project_needs_web_preview."""
from types import SimpleNamespace

import pytest

from execution._preview_guard import project_needs_web_preview


def _proj(artifact_type: str = "", topology: str = ""):
    return SimpleNamespace(
        artifact_type=artifact_type,
        deployment_topology=topology,
    )


class TestExplicitDeny:
    def test_pure_document_skipped(self):
        assert project_needs_web_preview(_proj("document", "static")) is False

    def test_document_without_topology_skipped(self):
        assert project_needs_web_preview(_proj("document", "")) is False

    def test_document_with_server_topology_still_skipped(self):
        # artifact_type=document wins regardless of topology
        assert project_needs_web_preview(_proj("document", "server")) is False

    def test_static_code_script_skipped(self):
        assert project_needs_web_preview(_proj("code", "static")) is False


class TestDefaultAllow:
    def test_none_project_allowed(self):
        assert project_needs_web_preview(None) is True

    def test_both_fields_empty_allowed(self):
        # ~57% of historical projects fall here — AA did not classify them
        assert project_needs_web_preview(_proj("", "")) is True

    def test_web_static_allowed(self):
        assert project_needs_web_preview(_proj("web", "static")) is True

    def test_web_server_allowed(self):
        assert project_needs_web_preview(_proj("web", "server")) is True

    def test_web_multi_service_allowed(self):
        assert project_needs_web_preview(_proj("web", "multi_service")) is True

    def test_design_static_allowed(self):
        # Design prototypes are typically clickable HTML
        assert project_needs_web_preview(_proj("design", "static")) is True

    def test_code_server_allowed(self):
        # Server-side script needs a running process to demo
        assert project_needs_web_preview(_proj("code", "server")) is True


class TestEdgeCases:
    def test_whitespace_only_fields_treated_as_empty(self):
        assert project_needs_web_preview(_proj("  ", "  ")) is True

    def test_missing_attrs_treated_as_empty(self):
        # Defensive: an object lacking the attributes should not crash
        bare = SimpleNamespace()
        assert project_needs_web_preview(bare) is True

    @pytest.mark.parametrize("at,topo,expected", [
        ("document", "static", False),
        ("document", "multi_service", False),
        ("code", "static", False),
        ("code", "multi_service", True),
        ("web", "", True),
        ("", "static", True),
        ("design", "multi_service", True),
    ])
    def test_matrix(self, at, topo, expected):
        assert project_needs_web_preview(_proj(at, topo)) is expected
