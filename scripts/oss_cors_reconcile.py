"""Idempotent OSS bucket CORS reconcile.

Declares per-bucket target Origin allowlist; backs up current rules; writes
target rules only when --apply is passed.

Usage:
    python scripts/oss_cors_reconcile.py --dry-run
    python scripts/oss_cors_reconcile.py --apply
    python scripts/oss_cors_reconcile.py --from-backup oss-cors-backup-pro-hive-20260512.json
"""
import argparse
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Source-of-truth Origin allowlist per bucket. Add new sub-sites here.
TARGET = {
    "pro-hive": [
        "https://bit.yisuitec.com",
        "https://ones.yisuitec.com",
        "http://localhost:5173",
    ],
    "test-hives": [
        "https://bittest.yisuitec.com",
        "https://onestest.yisuitec.com",
        "http://localhost:5173",
    ],
}

RULE_TEMPLATE = {
    "allowed_methods": ["GET", "PUT", "POST", "HEAD"],
    "allowed_headers": ["content-type"],
    "expose_headers": ["ETag", "x-oss-request-id"],
    "max_age_seconds": 3600,
}


def _get_bucket(bucket_name: str):
    """Lazy import oss2 to allow unit tests to mock without aliyun SDK."""
    import oss2
    endpoint = os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com")
    access_key = os.environ["OSS_ACCESS_KEY_ID"]
    secret_key = os.environ["OSS_ACCESS_KEY_SECRET"]
    auth = oss2.Auth(access_key, secret_key)
    return oss2.Bucket(auth, endpoint, bucket_name)


def _build_rules(origins):
    import oss2
    return [oss2.models.CorsRule(
        allowed_origins=origins,
        allowed_methods=RULE_TEMPLATE["allowed_methods"],
        allowed_headers=RULE_TEMPLATE["allowed_headers"],
        expose_headers=RULE_TEMPLATE["expose_headers"],
        max_age_seconds=RULE_TEMPLATE["max_age_seconds"],
    )]


def _serialize_rule(rule):
    return {
        "allowed_origins": list(rule.allowed_origins or []),
        "allowed_methods": list(rule.allowed_methods or []),
        "allowed_headers": list(rule.allowed_headers or []),
        "expose_headers": list(rule.expose_headers or []),
        "max_age_seconds": rule.max_age_seconds,
    }


def reconcile(apply: bool, backup_dir: Path = Path(".")):
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    for bucket_name, target_origins in TARGET.items():
        bucket = _get_bucket(bucket_name)

        try:
            current = bucket.get_bucket_cors()
            current_rules = [_serialize_rule(r) for r in current.rules]
            fetch_ok = True
        except Exception as e:
            # Try to detect NoSuchCors specifically; oss2 raises ServerError with code='NoSuchCorsConfiguration'
            err_code = getattr(e, "code", "") or ""
            if "NoSuchCors" in err_code or "NoSuchCors" in str(e):
                logger.info(f"[{bucket_name}] no CORS configured yet")
                current_rules = []
                fetch_ok = True
            else:
                logger.error(f"[{bucket_name}] get_bucket_cors failed: {e}; SKIPPING this bucket")
                fetch_ok = False
                if apply:
                    print(f"[{bucket_name}] SKIPPED — fetch failed, refusing to apply without valid backup")
                continue

        diff_msg = (
            f"[{bucket_name}] current_origins="
            f"{[r['allowed_origins'] for r in current_rules]} "
            f"-> target={target_origins}"
        )
        print(diff_msg)

        if not apply:
            continue

        # Idempotency short-circuit: skip put when current already matches target.
        if len(current_rules) == 1 and set(current_rules[0]["allowed_origins"]) == set(target_origins):
            print(f"[{bucket_name}] no change needed (already at target)")
            continue

        backup_path = backup_dir / f"oss-cors-backup-{bucket_name}-{ts}.json"
        backup_path.write_text(
            json.dumps(current_rules, indent=2, ensure_ascii=False)
        )
        print(f"[{bucket_name}] backup -> {backup_path}")

        new_rules = _build_rules(target_origins)
        import oss2
        bucket.put_bucket_cors(oss2.models.BucketCors(new_rules))
        print(f"[{bucket_name}] applied {len(target_origins)} origin(s)")


def restore_from_backup(backup_path: Path):
    data = json.loads(backup_path.read_text())
    # Bucket name may contain hyphens (e.g. pro-hive, test-hives), so anchor on
    # the trailing timestamp suffix to extract everything in between.
    match = re.match(r"oss-cors-backup-(.+)-(\d{8}_\d{6})$", backup_path.stem)
    if not match:
        raise ValueError(f"Cannot parse bucket from backup filename: {backup_path}")
    bucket_name = match.group(1)
    bucket = _get_bucket(bucket_name)
    import oss2
    rules = [oss2.models.CorsRule(**rule) for rule in data]
    bucket.put_bucket_cors(oss2.models.BucketCors(rules))
    print(f"[{bucket_name}] restored {len(rules)} rule(s) from {backup_path}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--from-backup", type=Path, default=None)
    parser.add_argument("--backup-dir", type=Path, default=Path("."))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    if args.from_backup:
        restore_from_backup(args.from_backup)
        return

    reconcile(apply=args.apply, backup_dir=args.backup_dir)


if __name__ == "__main__":
    main()
