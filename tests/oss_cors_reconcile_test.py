"""Tests for oss_cors_reconcile script (mock oss2 client)."""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest


def test_target_table_includes_required_origins():
    from scripts.oss_cors_reconcile import TARGET
    assert "https://ones.yisuitec.com" in TARGET["pro-hive"]
    assert "https://onestest.yisuitec.com" in TARGET["test-hives"]
    assert "https://bit.yisuitec.com" in TARGET["pro-hive"]


def test_dry_run_does_not_call_put(tmp_path):
    from scripts.oss_cors_reconcile import reconcile

    fake_bucket = MagicMock()
    fake_bucket.get_bucket_cors.return_value = MagicMock(rules=[])
    with patch("scripts.oss_cors_reconcile._get_bucket", return_value=fake_bucket):
        reconcile(apply=False, backup_dir=tmp_path)

    fake_bucket.put_bucket_cors.assert_not_called()


def test_apply_writes_backup_and_puts_cors(tmp_path):
    from scripts.oss_cors_reconcile import reconcile

    fake_bucket = MagicMock()
    existing_rule = MagicMock()
    existing_rule.allowed_origins = ["https://bit.yisuitec.com"]
    existing_rule.allowed_methods = ["GET", "PUT", "POST", "HEAD"]
    existing_rule.allowed_headers = ["content-type"]
    existing_rule.expose_headers = ["ETag", "x-oss-request-id"]
    existing_rule.max_age_seconds = 3600
    fake_bucket.get_bucket_cors.return_value = MagicMock(rules=[existing_rule])

    with patch("scripts.oss_cors_reconcile._get_bucket", return_value=fake_bucket):
        reconcile(apply=True, backup_dir=tmp_path)

    fake_bucket.put_bucket_cors.assert_called()
    backup_files = list(tmp_path.glob("oss-cors-backup-*.json"))
    assert backup_files, "expected backup JSON written"


def test_restore_from_backup_extracts_bucket_name_with_hyphen(tmp_path):
    """Bucket names containing '-' (pro-hive, test-hives) must be parsed correctly."""
    from scripts.oss_cors_reconcile import restore_from_backup
    backup_path = tmp_path / "oss-cors-backup-pro-hive-20260512_161234.json"
    backup_path.write_text(json.dumps([{
        "allowed_origins": ["https://bit.yisuitec.com"],
        "allowed_methods": ["GET", "PUT", "POST", "HEAD"],
        "allowed_headers": ["content-type"],
        "expose_headers": ["ETag"],
        "max_age_seconds": 3600,
    }]))

    captured = {}
    fake_bucket = MagicMock()

    def fake_get_bucket(name):
        captured["bucket_name"] = name
        return fake_bucket

    with patch("scripts.oss_cors_reconcile._get_bucket", side_effect=fake_get_bucket):
        restore_from_backup(backup_path)

    assert captured["bucket_name"] == "pro-hive", \
        f"expected 'pro-hive', got {captured['bucket_name']!r}"
    fake_bucket.put_bucket_cors.assert_called()


def test_restore_from_backup_handles_test_hives(tmp_path):
    from scripts.oss_cors_reconcile import restore_from_backup
    backup_path = tmp_path / "oss-cors-backup-test-hives-20260512_161234.json"
    backup_path.write_text(json.dumps([]))
    captured = {}
    fake_bucket = MagicMock()

    def fake_get_bucket(name):
        captured["bucket_name"] = name
        return fake_bucket

    with patch("scripts.oss_cors_reconcile._get_bucket", side_effect=fake_get_bucket):
        restore_from_backup(backup_path)
    assert captured["bucket_name"] == "test-hives"


def test_apply_skips_bucket_on_fetch_failure(tmp_path):
    """If get_bucket_cors fails (non-NoSuchCors), skip apply — never lose data."""
    from scripts.oss_cors_reconcile import reconcile
    fake_bucket = MagicMock()
    fake_bucket.get_bucket_cors.side_effect = RuntimeError("AccessDenied")
    with patch("scripts.oss_cors_reconcile._get_bucket", return_value=fake_bucket):
        reconcile(apply=True, backup_dir=tmp_path)
    fake_bucket.put_bucket_cors.assert_not_called()
    assert not list(tmp_path.glob("oss-cors-backup-*.json")), \
        "no backup should be written when fetch failed"


def test_apply_no_op_when_already_at_target_simple(tmp_path):
    """If current rules already match target, skip put_bucket_cors."""
    from scripts.oss_cors_reconcile import reconcile
    fake_bucket = MagicMock()
    existing_rule = MagicMock()
    existing_rule.allowed_origins = [
        "https://bit.yisuitec.com",
        "https://ones.yisuitec.com",
        "http://localhost:5173",
    ]
    existing_rule.allowed_methods = ["GET", "PUT", "POST", "HEAD"]
    existing_rule.allowed_headers = ["content-type"]
    existing_rule.expose_headers = ["ETag", "x-oss-request-id"]
    existing_rule.max_age_seconds = 3600
    fake_bucket.get_bucket_cors.return_value = MagicMock(rules=[existing_rule])
    # Monkey-patch TARGET to only one bucket for this test.
    with patch("scripts.oss_cors_reconcile.TARGET", {"pro-hive": [
        "https://bit.yisuitec.com", "https://ones.yisuitec.com", "http://localhost:5173",
    ]}):
        with patch("scripts.oss_cors_reconcile._get_bucket", return_value=fake_bucket):
            reconcile(apply=True, backup_dir=tmp_path)
    fake_bucket.put_bucket_cors.assert_not_called()
    assert not list(tmp_path.glob("oss-cors-backup-*.json"))
