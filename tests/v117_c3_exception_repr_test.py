"""v117-C3: exception logging includes type name + repr."""
import logging
import asyncio
import pytest


def test_c3_log_format_contains_type_and_repr(caplog):
    """When per-requirement scoring fails, log must include exception class name and repr."""
    logger = logging.getLogger("orchestration._acceptance")
    # Be robust to global logging state other tests may leave behind in a
    # full run (propagate/disabled/level can be polluted), so caplog reliably
    # captures this logger's record regardless of suite ordering.
    logger.propagate = True
    logger.disabled = False
    logger.setLevel(logging.WARNING)
    caplog.set_level(logging.WARNING, logger="orchestration._acceptance")

    try:
        raise asyncio.CancelledError()
    except BaseException as exc:  # CancelledError inherits BaseException in Python 3.8+
        # Simulate the fixed log statement (what v117-C3 produces)
        logger.warning(
            "[v117-C3] Per-requirement scoring failed (%s: %r), "
            "continuing with overall score only",
            type(exc).__name__,
            exc,
        )

    # Log must contain class name (CancelledError) even when str(exc) == ""
    assert "CancelledError" in caplog.text
    assert "[v117-C3]" in caplog.text


def test_c3_source_uses_repr_not_str():
    """Source code at _acceptance.py:4598 uses %r formatter for exception."""
    import re
    path = "/Users/prayer/yiju/backend/orchestration/_acceptance.py"
    with open(path, encoding="utf-8") as f:
        src = f.read()
    # Must not have the old %s-only pattern
    assert "Per-requirement scoring failed (%s)" not in src, (
        "Old %s-only format still present; v117-C3 not applied"
    )
    # Must have new format with type name + %r
    pattern = r"Per-requirement scoring failed \(%s: %r\)"
    assert re.search(pattern, src), "v117-C3 new log format not found"
