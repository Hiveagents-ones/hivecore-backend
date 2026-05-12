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
