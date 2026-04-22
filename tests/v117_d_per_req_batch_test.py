"""v117-D: per_req scoring batched into chunks of 20 + timeout raised to 300s.

Root cause of 3-version per_req=0 regression (v114/v115/v116):
the LLM Call 2 for 79 requirements exceeded the 60s asyncio.wait_for,
which was caught by string-match throttle detection
(str(TimeoutError())=='') and re-raised as an opaque failure.

Fix:
- A) timeout raised 60s -> 300s (5 min margin per 20-req chunk)
- B) chunk reqs into batches of 20 so each call is fast + isolated
- C) explicit TimeoutError branch with exponential retry
"""
import re
import sys
from pathlib import Path

ACCEPT_PATH = Path("/Users/prayer/yiju/backend/orchestration/_acceptance.py")


def test_v117d_chunk_helper_defined():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "def _chunk_ids" in src, "v117-D _chunk_ids helper not defined"


def test_v117d_timeout_raised_to_300():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert re.search(r"timeout=300", src), (
        "v117-D: per-req LLM call timeout not raised to 300s"
    )


def test_v117d_old_timeout_60_removed_from_per_req():
    """The old bare timeout=60 inside the per-req scoring block must be gone.

    Note: timeout=60 is still used for Call 1 (submit_score), so we only
    check that there is no timeout=60 AFTER the v117-D chunk marker.
    """
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # Find position of v117-D marker
    marker_pos = src.find("[v117-D] Per-req scoring:")
    assert marker_pos != -1, "v117-D chunk marker not found"
    # After the v117-D section, timeout=60 should not appear
    post_marker = src[marker_pos:]
    # The only timeout= in the per-req section should be 300
    per_req_timeouts = re.findall(r"timeout=(\d+)", post_marker[:5000])
    assert "60" not in per_req_timeouts, (
        f"timeout=60 still present in per-req section: {per_req_timeouts}"
    )


def test_v117d_timeout_error_handled_explicitly():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # Multi-line isinstance check; use re.DOTALL to match across newlines
    assert re.search(
        r"isinstance\s*\(\s*_e\s*,\s*\(\s*asyncio\.TimeoutError\s*,\s*TimeoutError\s*\)",
        src,
        re.DOTALL,
    ), "v117-D-C: TimeoutError not handled as explicit retryable branch"


def test_v117d_chunk_size_20():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "CHUNK_SIZE = 20" in src, "v117-D: chunk size not 20"


def test_v117d_per_req_uses_chunk_loop():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "[v117-D] Per-req scoring" in src, (
        "No v117-D chunking log line"
    )
    assert "[v117-D] Chunk" in src, "No per-chunk log line"


def test_v117d_chunk_ids_behavior():
    sys.path.insert(0, "/Users/prayer/yiju/backend")
    # Django settings needed for import
    import django
    import os
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hivecore.settings")
    try:
        django.setup()
    except Exception:
        pass
    from orchestration._acceptance import _chunk_ids
    assert _chunk_ids(["a", "b", "c", "d", "e"], 2) == [
        ["a", "b"], ["c", "d"], ["e"],
    ]
    assert _chunk_ids(list(range(79)), 20) == [
        list(range(0, 20)),
        list(range(20, 40)),
        list(range(40, 60)),
        list(range(60, 79)),
    ]
    assert _chunk_ids([], 20) == []
    # Exact 20 should give one chunk
    assert _chunk_ids(list(range(20)), 20) == [list(range(20))]
    # 21 gives two chunks
    assert _chunk_ids(list(range(21)), 20) == [
        list(range(20)), [20],
    ]


def test_v117d_results_extend_pattern():
    """Verify chunk results are accumulated with extend, not replace."""
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "results.extend(chunk_results)" in src, (
        "v117-D: chunk results not accumulated via extend()"
    )
