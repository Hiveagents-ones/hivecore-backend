"""Business error exception classes for the error code system."""

from typing import Any

from rest_framework.exceptions import APIException


class BusinessError(APIException):
    """Exception carrying a 7-digit business error code.

    Looks up the error definition from the global ErrorRegistry
    and provides structured response data for the exception handler.

    Args:
        code (`int`):
            7-digit error code (e.g. 4010001).
        params (`dict[str, Any] | None`, optional):
            Dynamic parameters for message interpolation.
        detail (`str | None`, optional):
            Optional override for the error message.

    Raises:
        ``ValueError``:
            If the error code is not registered.
    """

    def __init__(
        self,
        code: int,
        params: dict[str, Any] | None = None,
        detail: str | None = None,
    ) -> None:
        from core._error_registry import get_registry

        registry = get_registry()
        definition = registry.get(code)
        if definition is None:
            raise ValueError(f"Unknown error code: {code}")

        self.code = code
        self.params = params or {}
        self._definition = definition

        http_status = definition.get("http_status") or 500
        self.status_code = http_status

        if detail is None:
            detail = registry.render_message(
                definition["i18n"]["zh"]["message"],
                self.params,
            )
        super().__init__(detail=detail)

    @property
    def http_status(self) -> int | None:
        """The HTTP status code for this error.

        Returns:
            `int | None`:
                HTTP status from the error definition.
        """
        return self._definition.get("http_status")

    @property
    def module(self) -> str:
        """The module this error belongs to.

        Returns:
            `str`:
                Module name (e.g. ``"AUTH"``).
        """
        return self._definition["module"]

    @property
    def level(self) -> str:
        """The log level for this error.

        Returns:
            `str`:
                Level string (e.g. ``"INFO"``, ``"WARN"``, ``"ERROR"``).
        """
        return self._definition["level"]

    @property
    def should_alert(self) -> bool:
        """Whether this error should trigger an ops alert.

        Returns:
            `bool`:
                ``True`` if the ``alert`` flag is set in the definition.
        """
        return self._definition.get("alert", False)

    def get_message(self, lang: str = "zh") -> str:
        """Get the rendered message in the specified language.

        Falls back to Chinese if the requested language is not available.

        Args:
            lang (`str`):
                Language code (e.g. ``"zh"``, ``"en"``).

        Returns:
            `str`:
                The interpolated message string.
        """
        from core._error_registry import get_registry

        i18n = self._definition.get("i18n", {})
        lang_data = i18n.get(lang, i18n.get("zh", {}))
        template = lang_data.get("message", str(self.detail))
        return get_registry().render_message(template, self.params)

    def to_response_dict(self, lang: str = "zh") -> dict[str, Any]:
        """Produce the standard error response dictionary.

        Args:
            lang (`str`):
                Language code for the message.

        Returns:
            `dict[str, Any]`:
                Dictionary with ``code``, ``params``, and ``message`` keys.
        """
        return {
            "code": self.code,
            "params": self.params,
            "message": self.get_message(lang),
        }

    def __str__(self) -> str:
        return f"BusinessError({self.code}, module={self.module})"

    def __repr__(self) -> str:
        return f"BusinessError(code={self.code}, params={self.params})"
