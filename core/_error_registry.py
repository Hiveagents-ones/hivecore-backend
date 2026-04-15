"""Error code registry that loads definitions from YAML files.

Provides an ``ErrorRegistry`` class that discovers and validates YAML
error-code files under ``core/error_codes/``, merges them into an
in-memory lookup table, and exposes query helpers.
"""

import os
from pathlib import Path
from typing import Any


def _load_yaml(path: str) -> dict:
    """Lazy-load PyYAML and parse a file.

    Args:
        path (`str`):
            Absolute or relative filesystem path to a YAML file.

    Returns:
        `dict`:
            Parsed YAML content, or empty dict if the file is empty.
    """
    import yaml

    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _validate_with_schema(data: dict, schema: dict) -> None:
    """Lazy-load jsonschema and validate *data* against *schema*.

    Args:
        data (`dict`):
            The data to validate.
        schema (`dict`):
            A JSON-Schema document loaded from ``_schema.yaml``.

    Raises:
        ``jsonschema.ValidationError``:
            When *data* does not conform to *schema*.
    """
    import jsonschema

    jsonschema.validate(instance=data, schema=schema)


class ErrorRegistry:
    """In-memory registry of error code definitions.

    Error codes are loaded from YAML files in the ``core/error_codes/``
    directory. Files whose names start with ``_`` (e.g. ``_schema.yaml``)
    are skipped during loading.
    """

    _ERROR_CODES_DIR = Path(__file__).parent / "error_codes"

    def __init__(self) -> None:
        self._codes: dict[int, dict[str, Any]] = {}
        self._schema: dict | None = None

    def load(self) -> None:
        """Discover and load all YAML error-code files.

        Reads ``_schema.yaml`` (if present) for validation, then iterates
        over every ``*.yaml`` file in the error-codes directory whose name
        does not start with ``_``.

        Raises:
            ``FileNotFoundError``:
                If the error-codes directory does not exist.
            ``ValueError``:
                If any file fails schema validation or contains a
                duplicate error code.
        """
        codes_dir = self._ERROR_CODES_DIR
        if not codes_dir.is_dir():
            raise FileNotFoundError(
                f"Error codes directory not found: {codes_dir}"
            )

        schema_path = codes_dir / "_schema.yaml"
        if schema_path.exists():
            self._schema = _load_yaml(str(schema_path))

        for yaml_file in sorted(codes_dir.glob("*.yaml")):
            if yaml_file.name.startswith("_"):
                continue
            data = _load_yaml(str(yaml_file))
            if data:
                if self._schema:
                    self._validate(data)
                self._merge(data)

    def _validate(self, data: dict) -> None:
        """Validate *data* against the loaded JSON-Schema.

        Args:
            data (`dict`):
                A parsed YAML error-code file.

        Raises:
            ``ValueError``:
                Wraps the underlying ``jsonschema.ValidationError``.
        """
        if not self._schema:
            return
        try:
            _validate_with_schema(data, self._schema)
        except Exception as e:
            raise ValueError(f"Schema validation failed: {e}") from e

    def _merge(self, data: dict) -> None:
        """Merge parsed error-code definitions into the registry.

        String keys are converted to ``int``. Raises on duplicates.

        Args:
            data (`dict`):
                Mapping of string error-code keys to definition dicts.

        Raises:
            ``ValueError``:
                If a code already exists in the registry.
        """
        for code_str, definition in data.items():
            code = int(code_str)
            if code in self._codes:
                raise ValueError(
                    f"Duplicate error code: {code} "
                    f"(existing module={self._codes[code]['module']}, "
                    f"new module={definition.get('module')})"
                )
            self._codes[code] = definition

    def get(self, code: int) -> dict[str, Any] | None:
        """Look up an error-code definition by its numeric code.

        Args:
            code (`int`):
                The 7-digit error code.

        Returns:
            `dict[str, Any] | None`:
                The definition dict, or ``None`` if not found.
        """
        return self._codes.get(code)

    def get_by_module(self, module: str) -> dict[int, dict[str, Any]]:
        """Return all error codes belonging to *module*.

        Args:
            module (`str`):
                Module name (e.g. ``"AUTH"``, ``"PAY"``).

        Returns:
            `dict[int, dict[str, Any]]`:
                Subset of codes whose ``module`` field matches.
        """
        return {
            code: defn
            for code, defn in self._codes.items()
            if defn.get("module") == module
        }

    def all(self) -> dict[int, dict[str, Any]]:
        """Return a shallow copy of all registered error codes.

        Returns:
            `dict[int, dict[str, Any]]`:
                Full mapping of code to definition.
        """
        return dict(self._codes)

    @staticmethod
    def render_message(template: str, params: dict[str, Any]) -> str:
        """Interpolate *params* into a message *template*.

        If *params* is empty the template is returned unchanged.

        Args:
            template (`str`):
                A string with ``{name}`` placeholders.
            params (`dict[str, Any]`):
                Values to substitute.

        Returns:
            `str`:
                The rendered message.
        """
        if not params:
            return template
        return template.format(**params)

    def __len__(self) -> int:
        return len(self._codes)

    def __contains__(self, code: int) -> bool:
        return code in self._codes


_registry: ErrorRegistry | None = None


def get_registry() -> ErrorRegistry:
    """Return the module-level ``ErrorRegistry`` singleton.

    On the first call the registry is created and ``load()`` is invoked.
    Subsequent calls return the same instance.

    Returns:
        `ErrorRegistry`:
            The loaded singleton registry.
    """
    global _registry
    if _registry is None:
        _registry = ErrorRegistry()
        _registry.load()
    return _registry
