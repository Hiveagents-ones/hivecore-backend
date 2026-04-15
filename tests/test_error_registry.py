"""Tests for core._error_registry module."""

import pytest

from core._error_registry import ErrorRegistry, get_registry


class TestErrorRegistryLoad:
    """Tests for loading YAML files."""

    def test_load_discovers_yaml_files(self):
        """Registry should load more than 0 error codes from YAML files."""
        reg = ErrorRegistry()
        reg.load()
        assert len(reg) > 0

    def test_get_existing_code(self):
        """get() should return the AUTH definition for code 4010001."""
        reg = ErrorRegistry()
        reg.load()
        defn = reg.get(4010001)
        assert defn is not None
        assert defn["module"] == "AUTH"
        assert defn["type"] == "error"
        assert "i18n" in defn

    def test_get_nonexistent_code(self):
        """get() should return None for a code that does not exist."""
        reg = ErrorRegistry()
        reg.load()
        assert reg.get(9999999) is None

    def test_get_by_module(self):
        """get_by_module() should filter codes by module name."""
        reg = ErrorRegistry()
        reg.load()
        auth_codes = reg.get_by_module("AUTH")
        assert len(auth_codes) > 0
        for _code, defn in auth_codes.items():
            assert defn["module"] == "AUTH"

    def test_contains(self):
        """__contains__ should support the 'in' operator."""
        reg = ErrorRegistry()
        reg.load()
        assert 4010001 in reg
        assert 9999999 not in reg


class TestErrorRegistryValidation:
    """Tests for schema validation and duplicate detection."""

    def test_validate_rejects_bad_code(self):
        """_validate() should raise ValueError for data that violates schema."""
        reg = ErrorRegistry()
        reg.load()  # loads schema
        bad_data = {
            "9999999": {
                "module": "INVALID_MODULE",
                "type": "error",
            }
        }
        with pytest.raises(ValueError, match="Schema validation failed"):
            reg._validate(bad_data)

    def test_duplicate_code_raises(self):
        """_merge() should raise ValueError with 'Duplicate' for duplicate codes."""
        reg = ErrorRegistry()
        reg._codes[4010001] = {"module": "AUTH"}
        duplicate_data = {
            "4010001": {"module": "AUTH", "type": "error"},
        }
        with pytest.raises(ValueError, match="Duplicate"):
            reg._merge(duplicate_data)


class TestRenderMessage:
    """Tests for message template rendering."""

    def test_render_message_with_params(self):
        """render_message() should interpolate parameters into template."""
        template = "Upgrade to {tier} for limit of {limit}"
        result = ErrorRegistry.render_message(template, {"tier": "Pro", "limit": 100})
        assert result == "Upgrade to Pro for limit of 100"

    def test_render_message_without_params(self):
        """render_message() should return the template as-is with no params."""
        template = "Session expired, please log in again"
        result = ErrorRegistry.render_message(template, {})
        assert result == template


class TestGetRegistry:
    """Tests for the module-level singleton."""

    def test_get_registry_returns_loaded_instance(self):
        """get_registry() should return a loaded ErrorRegistry singleton."""
        # Reset the singleton for a clean test
        import core._error_registry as mod
        mod._registry = None

        reg = get_registry()
        assert isinstance(reg, ErrorRegistry)
        assert len(reg) > 0

    def test_get_registry_is_singleton(self):
        """get_registry() should return the same instance on repeated calls."""
        import core._error_registry as mod
        mod._registry = None

        reg1 = get_registry()
        reg2 = get_registry()
        assert reg1 is reg2
