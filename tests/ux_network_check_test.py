"""P0.3b: UX network-request contract cap."""
from orchestration._acceptance import _analyze_ux_network


CONTRACTS = [
    {"path": "/api/apk/download", "method": "POST"},
    {"path": "/api/points/balance", "method": "GET"},
    {"path": "/api/share/track", "method": "POST"},
]


def test_no_network_captured():
    report = "UX looks great! No network info."
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["captured_at_all"] is False
    assert out["total"] == 0


def test_all_hits_real_contracts():
    report = """
UX summary.
NETWORK: POST /api/apk/download → 200
NETWORK: GET /api/points/balance → 200
NETWORK: POST /api/share/track → 201
"""
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["captured_at_all"] is True
    assert out["total"] == 3
    assert out["hit"] == 3
    assert out["mock"] == 0


def test_mock_only_zero_contract_hits():
    report = """
NETWORK: GET /mock/apks.json → 200
NETWORK: GET data:image/png;base64,xxx → 200
NETWORK: GET https://placeholder.com/200x200 → 200
"""
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["total"] == 3
    assert out["hit"] == 0
    assert out["mock"] >= 2


def test_mixed_partial_hits():
    report = """
NETWORK: GET /api/apk/download → 200
NETWORK: GET /mock/banners.json → 200
"""
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["hit"] == 1
    assert out["mock"] == 1
    assert out["total"] == 2


def test_full_url_with_host_is_normalized():
    report = "NETWORK: GET http://localhost:8000/api/apk/download → 200"
    out = _analyze_ux_network(report, CONTRACTS)
    assert out["hit"] == 1
