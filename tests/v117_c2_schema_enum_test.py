"""v117-C2: scoring_prompt tool schema uses enum constraint on per_req id."""
import re
from pathlib import Path


ACCEPT_PATH = Path("/Users/prayer/yiju/backend/orchestration/_acceptance.py")


def test_c2_marker_present():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    assert "[v117-C2]" in src, "no v117-C2 marker"


def test_c2_schema_uses_enum_for_req_id():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # The id field schema must include enum constrained to req_ids (or equivalent)
    assert re.search(
        r'"enum"\s*:\s*(req_ids|list\(req_ids_set\)|sorted\(req_ids)',
        src,
    ), "schema not using enum=req_ids constraint for id"


def test_c2_description_mentions_main_req_only():
    src = ACCEPT_PATH.read_text(encoding="utf-8")
    # Description should forbid sub-ids or mention main req_ids
    lowered = src.lower()
    assert (
        "sub-id" in lowered
        or "sub id" in lowered
        or "sub-ids not allowed" in lowered
        or "main requirement id" in lowered
        or "main req_id" in lowered
    ), "schema description does not mention sub-id restriction or main req_id requirement"
