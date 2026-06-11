# backend/execution/management/commands/reembed_skills.py
"""Embed all is_public=True SkillRelease rows into __skill_profiles__.

Phase B Track C. Run after reembed_agents on deploy so the
knowledge_embeddings table exists (dropped by reembed_agents and
recreated on first PgVectorStore add).
"""
from __future__ import annotations

import asyncio
import logging

from django.core.management.base import BaseCommand
from execution.models import SkillRelease
from execution.services.skill_embedding import (
    build_skill_embedding_text,
    embed_query_text_sync,
    _store_skill_embedding_async,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Embed all is_public=True SkillRelease rows into __skill_profiles__.'

    def handle(self, *args, **opts):
        skills = list(
            SkillRelease.objects
            .filter(is_public=True, is_current=True)
            .exclude(tier=SkillRelease.Tier.RETIRED)
        )
        self.stdout.write(f'Embedding {len(skills)} public skills…')
        ok, fail = 0, 0
        for s in skills:
            try:
                vec = embed_query_text_sync(
                    name=s.name,
                    description_short=s.description_short or s.description[:500],
                )
                doc_id = f"{s.name}@{s.version}"
                asyncio.run(_store_skill_embedding_async(
                    doc_id=doc_id,
                    content=build_skill_embedding_text(
                        s.name, s.description_short or s.description[:500],
                    ),
                    embedding=vec,
                ))
                ok += 1
                if (ok + fail) % 10 == 0:
                    self.stdout.write(f'  progress: {ok + fail}/{len(skills)}')
            except Exception as e:
                fail += 1
                logger.warning('reembed failed for %s: %s', s.name, e)
        self.stdout.write(self.style.SUCCESS(
            f'Done. Embedded {ok}/{len(skills)} skills (fail={fail}).'
        ))
