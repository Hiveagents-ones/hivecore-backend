"""v114-2: api_validation stats parser."""
import inspect

from orchestration import _acceptance


def test_parse_api_stats_helper_exists():
    assert hasattr(_acceptance, "_parse_api_validation_stats")


def test_parse_api_stats_empty_report():
    from orchestration._acceptance import _parse_api_validation_stats
    result = _parse_api_validation_stats("")
    assert result == {"total": 0, "errors_404_500": 0, "status_codes": {}}


def test_parse_api_stats_counts_status_codes():
    from orchestration._acceptance import _parse_api_validation_stats
    report = """
    GET /api/foo → 200
    POST /api/bar → 500 Internal Server Error
    GET /api/baz → 404 Not Found
    GET /api/ok → 200
    """
    result = _parse_api_validation_stats(report)
    assert result["total"] == 4
    assert result["errors_404_500"] == 2
    assert result["status_codes"] == {200: 2, 500: 1, 404: 1}


def test_parse_api_stats_alternative_formats():
    from orchestration._acceptance import _parse_api_validation_stats
    report = "Request failed with status 503"
    result = _parse_api_validation_stats(report)
    assert result["total"] == 1
    assert result["errors_404_500"] == 1


def test_run_acceptance_stashes_stats():
    src = inspect.getsource(_acceptance)
    assert "_parse_api_validation_stats" in src
    assert "_last_api_validation_stats = _parse_api_validation_stats" in src or \
           "self._last_api_validation_stats =" in src, (
        "v114-2: _run_acceptance must stash stats to self._last_api_validation_stats"
    )
