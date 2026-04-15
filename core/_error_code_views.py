"""Views for querying the error code registry.

Exposes two read-only endpoints that return error code definitions as
JSON, with optional module-level filtering.
"""

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response


@api_view(["GET"])
@permission_classes([AllowAny])
def error_code_list(request: Request) -> Response:
    """List all error codes, optionally filtered by module query param.

    Query Parameters:
        module (`str`, optional):
            If provided, only return codes belonging to this module
            (e.g. ``AUTH``, ``PAY``).

    Returns:
        `Response`:
            JSON dict mapping string error codes to their definitions.
            Includes ``Cache-Control: public, max-age=3600`` header.
    """
    from core._error_registry import get_registry

    registry = get_registry()
    module = request.query_params.get("module")

    if module:
        codes = registry.get_by_module(module)
    else:
        codes = registry.all()

    # Convert int keys to strings for JSON serialisation
    data = {str(code): defn for code, defn in codes.items()}

    resp = Response(data)
    resp["Cache-Control"] = "public, max-age=3600"
    return resp


@api_view(["GET"])
@permission_classes([AllowAny])
def error_code_detail(request: Request, code: int) -> Response:
    """Get a single error code definition.

    Args:
        code (`int`):
            The 7-digit numeric error code.

    Returns:
        `Response`:
            JSON definition of the error code, or 404 if not found.
            Includes ``Cache-Control: public, max-age=3600`` header.
    """
    from core._error_registry import get_registry

    registry = get_registry()
    defn = registry.get(code)

    if defn is None:
        return Response(
            {"detail": f"Error code {code} not found."},
            status=404,
        )

    resp = Response(defn)
    resp["Cache-Control"] = "public, max-age=3600"
    return resp
