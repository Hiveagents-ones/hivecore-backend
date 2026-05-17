"""Drop knowledge_embeddings and re-embed all Agent profiles.

Phase B Track C (Section 4.3): the embedding dimension changes from
1024 (siliconflow BAAI/bge-large-zh-v1.5) to 2048 (DashScope
text-embedding-v4). Because pgvector binds dimension at table creation,
the ``knowledge_embeddings`` table must be dropped and recreated.

Currently this table holds ONE collection — ``__agent_profiles__``.
Verified at brainstorm 2026-05-17 that ``search_similar_agents`` has
zero callers, so re-embedding is a write-only refresh — no business
impact during the window.
"""
from __future__ import annotations

import asyncio
import logging
import os

import psycopg2
from django.core.management.base import BaseCommand

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Drop knowledge_embeddings table (required for dimension change) and '
        're-embed all Agent profiles into the new 2048d schema.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--drop-existing',
            action='store_true',
            help='Required confirmation flag. Drops knowledge_embeddings table.',
        )

    def handle(self, *args, **opts):
        if not opts['drop_existing']:
            self.stderr.write(
                'Refusing to proceed without --drop-existing flag. '
                'This command DROPS knowledge_embeddings and rebuilds it. '
                'Backup first if you have collections other than __agent_profiles__.'
            )
            return

        vector_url = os.environ.get('VECTOR_DATABASE_URL')
        if not vector_url:
            self.stderr.write('VECTOR_DATABASE_URL not configured.')
            return

        # Step 1: drop the table (raw SQL, no Django ORM)
        self.stdout.write('Dropping knowledge_embeddings table…')
        with psycopg2.connect(vector_url) as conn:
            with conn.cursor() as cur:
                cur.execute('DROP TABLE IF EXISTS knowledge_embeddings CASCADE;')
            conn.commit()
        self.stdout.write(self.style.SUCCESS('  Dropped.'))

        # Step 2: PgVectorStore lazy-creates the table on first add() — kick
        # off agent re-embedding which will trigger creation at new dimension.
        from api.models import Agent
        from execution.services.agent_embedding import embed_and_store_agent

        agents = list(Agent.objects.all())
        self.stdout.write(f'Re-embedding {len(agents)} agents…')

        ok, fail = 0, 0
        for agent in agents:
            try:
                ok_flag = asyncio.run(embed_and_store_agent(agent))
                if ok_flag:
                    ok += 1
                else:
                    fail += 1
                if (ok + fail) % 25 == 0:
                    self.stdout.write(
                        f'  progress: {ok + fail}/{len(agents)} (ok={ok}, fail={fail})'
                    )
            except Exception as e:
                fail += 1
                logger.warning('reembed failed for %s: %s', agent.agent_no, e)

        self.stdout.write(self.style.SUCCESS(
            f'Done. Re-embedded {ok}/{len(agents)} agents (fail={fail}).'
        ))
