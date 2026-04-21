"""v114-3: UX cap unified through v113-B diagnostic path."""
import inspect

from orchestration import _acceptance


def test_apply_score_caps_drops_ux_network_no_capture():
    src = inspect.getsource(_acceptance)
    pos = src.find("def _apply_score_caps")
    if pos == -1:
        pos = src.find("proposed_caps: list[tuple[float, str, str]] = []")
    assert pos > 0
    chunk = src[pos:pos + 4000]
    assert 'proposed_caps.append' in chunk, "baseline: method still has proposed_caps"
    no_capture_occurrences = chunk.count("ux_network_no_capture")
    if no_capture_occurrences > 0:
        lines_with = [
            L for L in chunk.split("\n") if "ux_network_no_capture" in L
        ]
        for L in lines_with:
            assert ("v114" in L.lower() or "removed" in L.lower()
                    or "replaced" in L.lower()), (
                f"v114-3: leftover ux_network_no_capture cap proposal: {L}"
            )


def test_apply_score_caps_drops_ux_network_all_mock():
    src = inspect.getsource(_acceptance)
    pos = src.find("def _apply_score_caps")
    if pos == -1:
        pos = src.find("proposed_caps: list[tuple[float, str, str]] = []")
    assert pos > 0
    chunk = src[pos:pos + 4000]
    all_mock_occurrences = chunk.count("ux_network_all_mock")
    if all_mock_occurrences > 0:
        lines_with = [
            L for L in chunk.split("\n") if "ux_network_all_mock" in L
        ]
        for L in lines_with:
            assert ("v114" in L.lower() or "removed" in L.lower()
                    or "replaced" in L.lower()), (
                f"v114-3: leftover ux_network_all_mock cap proposal: {L}"
            )


def test_per_req_empty_cap_preserved():
    """Safety net cap stays."""
    src = inspect.getsource(_acceptance)
    assert "per_req_empty_cap" in src


def test_v113b_trigger_checks_ux_network():
    """v114-3b: v113-B diagnostic cap block must check ux_network signal."""
    src = inspect.getsource(_acceptance)
    pos = src.find("v113-B: UX diagnostic cap")
    assert pos > 0
    chunk = src[pos:pos + 3000]
    assert "ux_network" in chunk, (
        "v114-3b: v113-B trigger must inspect acceptance['ux_network']"
    )
    assert ("captured_at_all" in chunk
            or ('"hit"' in chunk and '== 0' in chunk)
            or "hit.*== 0" in chunk), (
        "v114-3b: trigger must check captured_at_all or hit == 0 from ux_network"
    )
