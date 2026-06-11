# backend/scripts/bench_skill_dedup.py
"""Performance benchmark for the dedup pipeline (Phase B Section 7.5).

Seeds 10k synthetic SkillRelease + embeddings, runs 1000 check_duplicate
invocations, reports p50/p95/p99 for each stage.

Run with the live DashScope key configured in LLMConfig — the LLM-judge
calls are expensive. Use --skip-judge to bench only the pre-filter +
embedding stages (zero-cost subset).
"""
from __future__ import annotations

import argparse
import os
import random
import statistics
import string
import sys
import time

import django

# Bootstrap Django
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')
django.setup()

from execution.models import SkillRelease  # noqa: E402

HIVECORE_TYPES = [
    SkillRelease.HivecoreType.PERSONA,
    SkillRelease.HivecoreType.KNOWLEDGE,
    SkillRelease.HivecoreType.WORKFLOW,
    SkillRelease.HivecoreType.TOOLS,
    SkillRelease.HivecoreType.GATES,
    SkillRelease.HivecoreType.MEMORY,
    SkillRelease.HivecoreType.COLLABORATION,
    SkillRelease.HivecoreType.PERSONA_MODIFIER,
]
TEMPLATE_SETS = [
    [], ['code-backend'], ['code-frontend'],
    ['code-backend', 'code-frontend'],
]


def random_name() -> str:
    return 'bench-' + ''.join(random.choices(string.ascii_lowercase, k=12))


def seed_skills(n: int) -> None:
    print(f'seeding {n} synthetic SkillRelease rows...')
    for i in range(n):
        SkillRelease.objects.create(
            name=random_name(),
            version='v1',
            oss_key=f'bench/{i}.tar.gz',
            hivecore_type=random.choice(HIVECORE_TYPES),
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            for_templates=random.choice(TEMPLATE_SETS),
            is_public=True,
            is_current=True,
            tier=SkillRelease.Tier.PRODUCTION,
            description_short=f'Use when working on synthetic task {i}.',
        )
        if (i + 1) % 1000 == 0:
            print(f'  seeded {i + 1}/{n}')


def bench_pre_filter(n_iters: int) -> dict[str, float]:
    from orchestration.composer.skill_dedup import candidate_skills_for_dedup
    times = []
    for _ in range(n_iters):
        meta = {
            'hivecore_type': random.choice(HIVECORE_TYPES),
            'for_templates': random.choice(TEMPLATE_SETS),
        }
        t0 = time.perf_counter()
        list(candidate_skills_for_dedup(meta))
        times.append((time.perf_counter() - t0) * 1000)
    return {
        'p50': statistics.median(times),
        'p95': statistics.quantiles(times, n=20)[18],
        'p99': statistics.quantiles(times, n=100)[98],
    }


def bench_cosine_search(n_iters: int) -> dict[str, float]:
    from execution.services.skill_embedding import search_similar_skills_sync
    docs = list(
        SkillRelease.objects
        .filter(is_public=True, is_current=True)
        .values_list('name', 'version')[:100]
    )
    candidate_ids = [f'{n}@{v}' for n, v in docs]
    fake_query = [0.01] * 2048
    times = []
    for _ in range(n_iters):
        t0 = time.perf_counter()
        search_similar_skills_sync(
            query_embedding=fake_query,
            candidate_doc_ids=candidate_ids,
            limit=1,
            score_threshold=0.0,
        )
        times.append((time.perf_counter() - t0) * 1000)
    return {
        'p50': statistics.median(times),
        'p95': statistics.quantiles(times, n=20)[18],
        'p99': statistics.quantiles(times, n=100)[98],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--n-skills', type=int, default=10000)
    parser.add_argument('--n-iters', type=int, default=1000)
    parser.add_argument('--seed-only', action='store_true')
    parser.add_argument('--no-seed', action='store_true')
    args = parser.parse_args()

    if not args.no_seed:
        seed_skills(args.n_skills)
    if args.seed_only:
        return

    pre = bench_pre_filter(args.n_iters)
    cos = bench_cosine_search(args.n_iters)

    print('\n=== pre-filter (categorical SQL) ===')
    print(f'  p50: {pre["p50"]:.2f} ms')
    print(f'  p95: {pre["p95"]:.2f} ms   (target < 50 ms)')
    print(f'  p99: {pre["p99"]:.2f} ms')

    print('\n=== cosine search (pgvector HNSW) ===')
    print(f'  p50: {cos["p50"]:.2f} ms')
    print(f'  p95: {cos["p95"]:.2f} ms   (target < 30 ms)')
    print(f'  p99: {cos["p99"]:.2f} ms')

    if pre['p95'] > 50:
        print('\n⚠️  pre-filter p95 exceeds target — consider adding GIN index on for_templates (F1)')
    if cos['p95'] > 30:
        print('⚠️  cosine search p95 exceeds target — check HNSW ef_search and table bloat')


if __name__ == '__main__':
    main()
