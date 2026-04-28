"""Custom DRF exception handler for the business error code system.

Converts ``BusinessError`` and standard DRF exceptions into a uniform
``{"code", "params", "message"}`` response format.
"""

import logging
from typing import Any

from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger(__name__)

_DRF_STATUS_TO_CODE: dict[int, int] = {
    400: 4990001,
    401: 4010001,
    403: 4030003,
    404: 4990003,
    405: 4990001,
    413: 4990002,
    429: 4990001,
}

_LEVEL_TO_LOG = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARN": logging.WARNING,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "FATAL": logging.CRITICAL,
}


def _detect_language(request: Any) -> str:
    """Detect language from the Accept-Language header.

    Defaults to ``"zh"``; switches to ``"en"`` if the header value
    starts with ``"en"``.

    Args:
        request:
            The DRF request object.

    Returns:
        `str`:
            ``"zh"`` or ``"en"``.
    """
    accept = ""
    if hasattr(request, "META") and isinstance(request.META, dict):
        accept = request.META.get("HTTP_ACCEPT_LANGUAGE", "")
    if not accept and hasattr(request, "headers"):
        accept = request.headers.get("Accept-Language", "")
    if accept and accept.lower().startswith("en"):
        return "en"
    return "zh"


def _extract_drf_message(detail: Any) -> str:
    """Extract a human-readable message from DRF exception detail.

    Args:
        detail:
            The ``detail`` attribute of a DRF exception.  May be a
            ``str``, ``list``, or ``dict``.

    Returns:
        `str`:
            A single string suitable for the ``message`` field.
    """
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return str(detail[0]) if detail else ""
    if isinstance(detail, dict):
        if "detail" in detail:
            return _extract_drf_message(detail["detail"])
        # Validation errors: {"field": ["error", ...], ...}
        parts = []
        for field, errors in detail.items():
            if isinstance(errors, list):
                err_str = ", ".join(str(e) for e in errors)
            else:
                err_str = str(errors)
            parts.append(f"{field}: {err_str}")
        return "; ".join(parts)
    return str(detail)


def custom_exception_handler(
    exc: Exception,
    context: dict[str, Any],
) -> Response | None:
    """Unified exception handler for DRF views.

    Handles two categories of exceptions:

    1. **BusinessError** — renders the structured response dict using the
       error definition's i18n message at the detected language, and logs
       at the level declared in the error definition.
    2. **Standard DRF exceptions** — wraps them into the same
       ``{"code", "params", "message"}`` envelope using a fallback
       business code looked up from ``_DRF_STATUS_TO_CODE``.

    Non-DRF exceptions are left to Django's default handler (returns
    ``None``).

    Args:
        exc (`Exception`):
            The exception instance.
        context (`dict[str, Any]`):
            DRF context dict containing ``request`` and ``view``.

    Returns:
        `Response | None`:
            A DRF ``Response`` with structured error data, or ``None``
            if the exception is not handled.
    """
    from core._exceptions import BusinessError

    request = context.get("request")
    lang = _detect_language(request) if request else "zh"

    # --- BusinessError ---------------------------------------------------
    if isinstance(exc, BusinessError):
        log_level = _LEVEL_TO_LOG.get(exc.level, logging.ERROR)
        logger.log(log_level, "BusinessError %s: %s", exc.code, exc)

        data = exc.to_response_dict(lang)
        data["error"] = data["message"]
        return Response(data, status=exc.status_code)

    # --- Standard DRF exceptions -----------------------------------------
    response = drf_exception_handler(exc, context)
    if response is not None:
        from core._error_registry import get_registry

        status = response.status_code
        fallback_code = _DRF_STATUS_TO_CODE.get(status, 4990001)
        debug_detail = _extract_drf_message(response.data)

        # Render the canonical i18n message from the registry rather than
        # leaking the upstream library's debug string (e.g. simplejwt's
        # "Given token not valid for any token type") to the client. The
        # original detail is still logged for debugging.
        registry = get_registry()
        defn = registry.get(fallback_code)
        if defn is not None:
            i18n = defn.get("i18n", {})
            lang_data = i18n.get(lang, i18n.get("zh", {}))
            template = lang_data.get("message", debug_detail)
            message = registry.render_message(template, {})
        else:
            message = debug_detail

        logger.warning(
            "DRF exception [%s] status=%s code=%s detail=%s",
            type(exc).__name__,
            status,
            fallback_code,
            debug_detail,
        )

        response.data = {
            "code": fallback_code,
            "params": {},
            "message": message,
            "error": message,
        }
        return response

    # --- Non-DRF exceptions → let Django handle --------------------------
    return None
