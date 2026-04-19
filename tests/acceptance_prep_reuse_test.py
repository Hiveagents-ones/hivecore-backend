# -*- coding: utf-8 -*-
"""v105 P4.13: acceptance-prep cache reused across rounds."""
import json
import os
import tempfile


def test_prep_cache_write_and_read():
    from orchestration._acceptance import (
        _write_prep_cache, _read_prep_cache,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        summary = "PREP_COMPLETE\n- project: Vue + Node\n- playwright: ok"
        usage = {"input_tokens": 500, "output_tokens": 200}
        _write_prep_cache(shared_dir, summary, usage)
        cached = _read_prep_cache(shared_dir)
        assert cached is not None
        assert cached["summary"] == summary
        assert cached["usage"] == usage


def test_prep_cache_read_missing_returns_none():
    from orchestration._acceptance import _read_prep_cache
    with tempfile.TemporaryDirectory() as shared_dir:
        assert _read_prep_cache(shared_dir) is None


def test_prep_cache_empty_shared_dir_is_noop():
    from orchestration._acceptance import (
        _read_prep_cache, _write_prep_cache,
    )
    assert _read_prep_cache(None) is None
    assert _read_prep_cache("") is None
    _write_prep_cache(None, "x", {})  # must not raise
    _write_prep_cache("", "x", {})


def test_prep_cache_corrupt_file_returns_none():
    from orchestration._acceptance import _read_prep_cache
    with tempfile.TemporaryDirectory() as shared_dir:
        path = os.path.join(shared_dir, "acceptance_tooling.json")
        with open(path, "w") as f:
            f.write("not json {{{")
        assert _read_prep_cache(shared_dir) is None


def test_prep_cache_file_shape():
    """Expected JSON keys: summary, usage, written_at."""
    from orchestration._acceptance import _write_prep_cache
    with tempfile.TemporaryDirectory() as shared_dir:
        _write_prep_cache(
            shared_dir, "PREP_COMPLETE x",
            {"input_tokens": 100},
        )
        path = os.path.join(shared_dir, "acceptance_tooling.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert "summary" in data
        assert "usage" in data
        assert "written_at" in data


def test_prep_cache_none_usage_stored_as_empty_dict():
    """_write_prep_cache with usage=None stores {}."""
    from orchestration._acceptance import (
        _read_prep_cache, _write_prep_cache,
    )
    with tempfile.TemporaryDirectory() as shared_dir:
        _write_prep_cache(shared_dir, "x", None)
        cached = _read_prep_cache(shared_dir)
        assert cached["usage"] == {}
