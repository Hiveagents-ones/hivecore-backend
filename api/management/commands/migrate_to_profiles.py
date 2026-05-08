"""Group existing LLMConfig rows into LLMProfile bundles.

Scans every LLMConfig row that doesn't yet bind to a profile, groups
by ``(provider, base_url, api_key_plaintext)``, creates one
LLMProfile per group, then rewrites each row to:

* point at its profile via FK,
* clear ``base_url`` / ``api_key_encrypted`` / ``auth_token_encrypted``
  (delegating those to the profile),
* blank ``model_id`` when every member of the group shares the same
  value (so changing ``profile.default_model_id`` updates all of them
  at once).

Idempotent — re-running detects rows already bound and skips them.
``--dry-run`` previews the grouping without writing.

Profile names are auto-generated: ``<provider>-<host>[-N]`` where N
disambiguates collisions on the same provider+host but different
keys.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any
from urllib.parse import urlparse

from django.core.management.base import BaseCommand
from django.db import transaction

from api._llm_secrets import decrypt, encrypt
from api.models import LLMConfig, LLMProfile


def _group_key(row: LLMConfig) -> tuple[str, str, str, str] | None:
    """Return (provider, base_url, api_key, auth_token) tuple,
    or None if the row has neither URL nor key (skip it).
    """
    api_key = (
        decrypt(bytes(row.api_key_encrypted))
        if row.api_key_encrypted else ""
    )
    auth_token = (
        decrypt(bytes(row.auth_token_encrypted))
        if row.auth_token_encrypted else ""
    )
    if not row.base_url and not api_key and not auth_token:
        return None
    return (row.provider or "", row.base_url or "", api_key, auth_token)


def _suggest_name(provider: str, base_url: str, used: set[str]) -> str:
    host = urlparse(base_url).netloc.split(".")[0] if base_url else "default"
    base = f"{provider or 'unknown'}-{host}" if provider else host
    candidate = base
    i = 2
    while candidate in used:
        candidate = f"{base}-{i}"
        i += 1
    used.add(candidate)
    return candidate


class Command(BaseCommand):
    help = (
        "Group existing LLMConfig rows by (provider, base_url, api_key) "
        "into LLMProfile bundles."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Show grouping without writing.",
        )

    def handle(self, *args: Any, **options: Any):
        dry = options["dry_run"]
        candidates = LLMConfig.objects.filter(profile__isnull=True)
        if not candidates.exists():
            self.stdout.write(self.style.NOTICE(
                "No unbound LLMConfig rows; nothing to do."
            ))
            return

        # group rows by key
        groups: dict[
            tuple[str, str, str, str], list[LLMConfig],
        ] = defaultdict(list)
        skipped: list[str] = []
        for row in candidates:
            key = _group_key(row)
            if key is None:
                skipped.append(row.purpose)
                continue
            groups[key].append(row)

        if skipped:
            self.stdout.write(self.style.WARNING(
                f"Skipped (no URL/key): {', '.join(skipped)}"
            ))

        existing_names = set(
            LLMProfile.objects.values_list("name", flat=True),
        )

        with transaction.atomic():
            for (provider, base_url, api_key, auth_token), rows in groups.items():
                # Existing profile match? avoid duplicates on re-runs by
                # checking provider + base_url + decrypted key.
                profile = None
                for cand in LLMProfile.objects.filter(
                    provider=provider, base_url=base_url,
                ):
                    cand_key = (
                        decrypt(bytes(cand.api_key_encrypted))
                        if cand.api_key_encrypted else ""
                    )
                    cand_auth = (
                        decrypt(bytes(cand.auth_token_encrypted))
                        if cand.auth_token_encrypted else ""
                    )
                    if cand_key == api_key and cand_auth == auth_token:
                        profile = cand
                        break

                # Decide default_model_id: only if all rows agree
                models = {r.model_id or "" for r in rows}
                shared_model = (
                    next(iter(models)) if len(models) == 1 else ""
                )

                if profile is None:
                    name = _suggest_name(provider, base_url, existing_names)
                    payload = {
                        "name": name,
                        "provider": provider,
                        "base_url": base_url,
                        "api_key_encrypted": encrypt(api_key),
                        "auth_token_encrypted": encrypt(auth_token),
                        "default_model_id": shared_model,
                    }
                    if dry:
                        self.stdout.write(self.style.NOTICE(
                            f"[DRY] new profile {name!r} provider={provider} "
                            f"base={base_url} default_model={shared_model!r} "
                            f"binding {len(rows)} row(s)"
                        ))
                    else:
                        profile = LLMProfile.objects.create(**payload)
                        self.stdout.write(self.style.SUCCESS(
                            f"[CREATED] profile {profile.name!r} "
                            f"binding {len(rows)} row(s)"
                        ))
                else:
                    # If existing profile has no default but all rows agree, set it.
                    if shared_model and not profile.default_model_id:
                        if not dry:
                            profile.default_model_id = shared_model
                            profile.save(
                                update_fields=["default_model_id", "updated_at"],
                            )
                    self.stdout.write(self.style.NOTICE(
                        f"[REUSE] profile {profile.name!r} "
                        f"binding {len(rows)} additional row(s)"
                    ))

                # rebind rows
                for row in rows:
                    if dry:
                        self.stdout.write(
                            f"  [DRY]   {row.purpose} -> "
                            f"{name if profile is None else profile.name}"
                        )
                        continue
                    row.profile = profile
                    row.base_url = ""
                    row.api_key_encrypted = b""
                    row.auth_token_encrypted = b""
                    if shared_model and profile.default_model_id == shared_model:
                        row.model_id = ""  # let profile.default supply it
                    row.save()
                    self.stdout.write(
                        f"  [BOUND] {row.purpose} -> {profile.name}"
                    )
