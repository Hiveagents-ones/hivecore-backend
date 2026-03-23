#!/usr/bin/env python3
"""Layer 1: DashScope API stress test.

Measures raw QPM/QPS capacity of the DashScope qwen3.5-plus endpoint.
No Django, no Celery — pure API calls.

Usage:
    # Quick sanity check (5 concurrent, 20 total)
    python tests/stress/test_dashscope_qpm.py

    # Moderate load
    python tests/stress/test_dashscope_qpm.py --concurrency 20 --total 100

    # Find the ceiling
    python tests/stress/test_dashscope_qpm.py --concurrency 50 --total 200

    # Custom model
    python tests/stress/test_dashscope_qpm.py --model qwen3.5-flash --concurrency 30
"""
from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import time


# ── Config ────────────────────────────────────────────────────────
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
DEFAULT_MODEL = "qwen3.5-plus"
DEFAULT_API_KEY = os.environ.get(
    "AGENT_LLM_API_KEY",
    os.environ.get("DASHSCOPE_API_KEY", ""),
)


async def single_call(
    client,
    model: str,
    idx: int,
    streaming: bool = False,
) -> dict:
    """Fire one LLM request and return timing + status."""
    t0 = time.monotonic()
    ttft = None
    error = None
    output_tokens = 0

    try:
        if streaming:
            with client.messages.stream(
                model=model,
                max_tokens=64,
                messages=[{"role": "user", "content": f"Say hello #{idx}"}],
            ) as stream:
                for text in stream.text_stream:
                    if ttft is None:
                        ttft = time.monotonic() - t0
                    output_tokens += len(text)
        else:
            resp = client.messages.create(
                model=model,
                max_tokens=64,
                messages=[{"role": "user", "content": f"Say hello #{idx}"}],
            )
            output_tokens = getattr(
                getattr(resp, "usage", None), "output_tokens", 0
            )
    except Exception as e:
        error = str(e)

    elapsed = time.monotonic() - t0
    return {
        "idx": idx,
        "latency": elapsed,
        "ttft": ttft,
        "error": error,
        "output_tokens": output_tokens,
    }


async def stress_test(
    concurrency: int,
    total: int,
    model: str,
    base_url: str,
    api_key: str,
    streaming: bool,
) -> None:
    """Run stress test with bounded concurrency."""
    from anthropic import Anthropic

    client = Anthropic(auth_token=api_key, base_url=base_url)

    sem = asyncio.Semaphore(concurrency)
    results: list[dict] = []

    async def bounded_call(i: int):
        async with sem:
            # Anthropic SDK is sync, run in thread pool
            loop = asyncio.get_event_loop()
            r = await loop.run_in_executor(
                None, lambda: asyncio.run(single_call(client, model, i, streaming))
            )
            results.append(r)
            # Progress indicator
            done = len(results)
            if done % 10 == 0 or done == total:
                print(f"  进度: {done}/{total}", flush=True)

    print(f"\n{'=' * 60}")
    print(f"DashScope QPM 压测")
    print(f"  模型: {model}")
    print(f"  端点: {base_url}")
    print(f"  并发: {concurrency}")
    print(f"  总量: {total}")
    print(f"  模式: {'streaming' if streaming else 'non-streaming'}")
    print(f"{'=' * 60}\n")

    t_start = time.monotonic()
    # Use thread pool for sync SDK
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        loop = asyncio.get_event_loop()
        futures = []
        for i in range(total):
            fut = loop.run_in_executor(
                pool,
                lambda idx=i: asyncio.run(
                    single_call(client, model, idx, streaming)
                ),
            )
            futures.append(fut)
        for coro in asyncio.as_completed(futures):
            r = await coro
            results.append(r)
            done = len(results)
            if done % 10 == 0 or done == total:
                print(f"  进度: {done}/{total}", flush=True)

    t_total = time.monotonic() - t_start

    # ── Analysis ──────────────────────────────────────────────
    errors = [r for r in results if r["error"]]
    successes = [r for r in results if not r["error"]]
    latencies = [r["latency"] for r in successes]

    print(f"\n{'─' * 60}")
    print(f"结果汇总")
    print(f"{'─' * 60}")
    print(f"  总耗时:      {t_total:.1f}s")
    print(f"  成功/失败:   {len(successes)}/{len(errors)}")
    print(f"  实际 QPS:    {len(successes) / t_total:.1f}")
    print(f"  实际 QPM:    {len(successes) / t_total * 60:.0f}")

    if latencies:
        latencies.sort()
        print(f"\n  延迟分布:")
        print(f"    P50:  {latencies[len(latencies) // 2]:.2f}s")
        print(f"    P90:  {latencies[int(len(latencies) * 0.9)]:.2f}s")
        print(f"    P95:  {latencies[int(len(latencies) * 0.95)]:.2f}s")
        print(f"    P99:  {latencies[int(len(latencies) * 0.99)]:.2f}s")
        print(f"    Min:  {min(latencies):.2f}s")
        print(f"    Max:  {max(latencies):.2f}s")
        print(f"    Avg:  {statistics.mean(latencies):.2f}s")

    if streaming:
        ttfts = [r["ttft"] for r in successes if r["ttft"] is not None]
        if ttfts:
            ttfts.sort()
            print(f"\n  TTFT 分布:")
            print(f"    P50:  {ttfts[len(ttfts) // 2]:.2f}s")
            print(f"    P95:  {ttfts[int(len(ttfts) * 0.95)]:.2f}s")
            print(f"    Avg:  {statistics.mean(ttfts):.2f}s")

    if errors:
        print(f"\n  错误详情:")
        # Group by error type
        error_types: dict[str, int] = {}
        for r in errors:
            key = r["error"][:80]
            error_types[key] = error_types.get(key, 0) + 1
        for err, count in error_types.items():
            print(f"    [{count}x] {err}")

    # ── 429 detection ─────────────────────────────────────────
    rate_limited = [r for r in errors if "429" in (r["error"] or "")]
    if rate_limited:
        print(f"\n  ⚠️  429 限流: {len(rate_limited)} 次")
        print(f"  实际可用 QPM 约: {len(successes) / t_total * 60:.0f}")
    else:
        print(f"\n  ✅ 无 429 限流，可继续加压")

    print(f"{'─' * 60}\n")


def main():
    parser = argparse.ArgumentParser(description="DashScope QPM stress test")
    parser.add_argument("-c", "--concurrency", type=int, default=5)
    parser.add_argument("-n", "--total", type=int, default=20)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--api-key", default=DEFAULT_API_KEY)
    parser.add_argument("--streaming", action="store_true", default=False)
    args = parser.parse_args()

    if not args.api_key:
        print("❌ 需要设置 AGENT_LLM_API_KEY 或 --api-key")
        return

    asyncio.run(
        stress_test(
            concurrency=args.concurrency,
            total=args.total,
            model=args.model,
            base_url=args.base_url,
            api_key=args.api_key,
            streaming=args.streaming,
        )
    )


if __name__ == "__main__":
    main()
