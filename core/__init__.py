"""Core module for HiveCore error code system.

Public API::

    from core import BusinessError, get_registry

    # Raise a business error
    raise BusinessError(4010001)

    # Raise with dynamic params
    raise BusinessError(4040001, params={"tier": "免费版", "limit": "10MB"})

    # Query the registry
    registry = get_registry()
    entry = registry.get(4010001)
"""


def get_registry():
    """Get the global error code registry (lazy-loaded singleton).

    Returns:
        ``ErrorRegistry``: The initialized registry instance.
    """
    from core._error_registry import get_registry as _get

    return _get()


# Re-export BusinessError class for convenience
# Usage: from core import BusinessError
def __getattr__(name):
    """Lazy attribute access for BusinessError."""
    if name == "BusinessError":
        from core._exceptions import BusinessError

        return BusinessError
    raise AttributeError(f"module 'core' has no attribute {name!r}")
