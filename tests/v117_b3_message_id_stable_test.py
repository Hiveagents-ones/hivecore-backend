"""v117-B3: A2A messageId is stable (execution_round_id + agent identifier)."""
import re
from pathlib import Path


ORCH_PATH = Path("/Users/prayer/yiju/backend/orchestration/container_orchestrator.py")


def test_b3_no_bare_uuid4_messageId():
    """No more messageId=str(uuid.uuid4()) in streaming construction paths."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    lines = src.splitlines()
    offending = []
    for i, line in enumerate(lines, 1):
        if "messageId=str(uuid.uuid4())" in line:
            offending.append((i, line.strip()))
    assert not offending, (
        f"v117-B3: bare uuid4 messageId still present at lines: {offending}"
    )


def test_b3_stable_message_id_pattern_present():
    """Replacement uses execution_round_id + agent role/id in messageId."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    assert "[v117-B3]" in src, "No v117-B3 marker comment"
    # Must use execution_round_id in messageId construction (both sites)
    # Note: pattern uses a broader match to handle f-strings containing inner quotes
    # (e.g., `or ''` fallback in the f-string expression)
    stable_patterns = re.findall(
        r'messageId\s*=\s*f["\'].*?execution_round_id.*?["\']',
        src,
    )
    # Expect at least 2 occurrences (the two original uuid4 sites)
    assert len(stable_patterns) >= 2, (
        f"Expected >=2 stable messageId f-strings using execution_round_id, "
        f"got {len(stable_patterns)}"
    )
