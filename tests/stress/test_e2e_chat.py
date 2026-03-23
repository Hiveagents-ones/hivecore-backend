#!/usr/bin/env python3
"""Layer 3: End-to-end chat API stress test.

Full HTTP request flow: Auth → Create conversation → POST chat-stream → measure.
Simulates real concurrent users hitting the production API.

Usage:
    # Against staging server (default)
    python tests/stress/test_e2e_chat.py --users 5 --rounds 3

    # Against production
    python tests/stress/test_e2e_chat.py \
        --base-url https://mainapi.yisuitec.com \
        --users 10 --rounds 5

    # With custom auth
    python tests/stress/test_e2e_chat.py --token "your-jwt-token" --users 5

Environment variables:
    STRESS_BASE_URL   - API base URL
    STRESS_TOKEN      - JWT access token (skip login)
    STRESS_EMAIL      - Login email
    STRESS_CODE       - Login verification code
"""
from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import time
from dataclasses import dataclass, field


@dataclass
class RequestResult:
    """Result of a single chat-stream request."""

    user_idx: int
    round_idx: int
    status_code: int = 0
    latency: float = 0.0  # HTTP response time (not LLM completion)
    stream_id: str = ""
    error: str = ""


@dataclass
class UserSession:
    """A simulated user session."""

    idx: int
    token: str = ""
    conversation_id: int = 0
    results: list[RequestResult] = field(default_factory=list)


async def login(session, base_url: str, email: str, code: str) -> str:
    """Login and return access token."""
    import aiohttp

    async with aiohttp.ClientSession() as http:
        resp = await http.post(
            f"{base_url}/auth/email/verify/",
            json={"email": email, "code": code},
        )
        data = await resp.json()
        if resp.status != 200:
            raise RuntimeError(f"Login failed: {resp.status} {data}")
        return data.get("access", "")


async def create_conversation(
    base_url: str,
    token: str,
) -> int:
    """Create a test conversation, return its ID."""
    import aiohttp

    async with aiohttp.ClientSession() as http:
        resp = await http.post(
            f"{base_url}/api/conversations/",
            headers={"Authorization": f"Bearer {token}"},
            json={"title": f"压测会话 {time.strftime('%H:%M:%S')}"},
        )
        data = await resp.json()
        if resp.status not in (200, 201):
            raise RuntimeError(f"Create conversation failed: {resp.status} {data}")
        return data["id"]


async def send_chat(
    base_url: str,
    token: str,
    conversation_id: int,
    content: str,
) -> tuple[int, float, str, str]:
    """POST to chat-stream, return (status, latency, stream_id, error)."""
    import aiohttp

    t0 = time.monotonic()
    try:
        async with aiohttp.ClientSession() as http:
            resp = await http.post(
                f"{base_url}/api/conversations/{conversation_id}/chat-stream/",
                headers={"Authorization": f"Bearer {token}"},
                json={"content": content},
                timeout=aiohttp.ClientTimeout(total=30),
            )
            latency = time.monotonic() - t0
            data = await resp.json()

            if resp.status == 200:
                return resp.status, latency, data.get("stream_id", ""), ""
            else:
                return resp.status, latency, "", str(data)

    except Exception as e:
        return 0, time.monotonic() - t0, "", str(e)


async def simulate_user(
    user: UserSession,
    base_url: str,
    rounds: int,
    think_time: float,
):
    """Simulate one user sending multiple messages."""
    messages = [
        "我想做一个在线教育平台",
        "需要视频课程、直播教学、作业提交功能",
        "后端用Python，前端用React",
        "还需要支付系统和学习进度追踪",
        "加一个AI辅导助手功能",
        "需要教师管理后台",
        "学生端要支持移动端",
        "需要数据分析看板",
    ]

    for r in range(rounds):
        msg = messages[r % len(messages)]
        content = f"[用户{user.idx}] {msg}"

        status, latency, stream_id, error = await send_chat(
            base_url, user.token, user.conversation_id, content
        )

        result = RequestResult(
            user_idx=user.idx,
            round_idx=r,
            status_code=status,
            latency=latency,
            stream_id=stream_id,
            error=error,
        )
        user.results.append(result)

        status_emoji = "✅" if status == 200 else "❌"
        print(
            f"  {status_emoji} 用户{user.idx} 轮{r + 1}: "
            f"status={status} latency={latency:.2f}s"
            + (f" error={error[:60]}" if error else "")
        )

        if r < rounds - 1:
            await asyncio.sleep(think_time)


async def run_stress(
    base_url: str,
    token: str,
    num_users: int,
    rounds: int,
    think_time: float,
    stagger: float,
):
    """Run the full E2E stress test."""
    print(f"\n{'=' * 60}")
    print(f"E2E Chat API 压测")
    print(f"  端点:     {base_url}")
    print(f"  并发用户: {num_users}")
    print(f"  每用户轮: {rounds}")
    print(f"  思考间隔: {think_time}s")
    print(f"  用户错开: {stagger}s")
    print(f"  预计请求: {num_users * rounds}")
    print(f"{'=' * 60}\n")

    # ── Setup users ───────────────────────────────────────────
    users = []
    for i in range(num_users):
        u = UserSession(idx=i, token=token)
        try:
            u.conversation_id = await create_conversation(base_url, token)
            print(f"  用户{i}: conversation_id={u.conversation_id}")
        except Exception as e:
            print(f"  ❌ 用户{i} 创建会话失败: {e}")
            continue
        users.append(u)

    if not users:
        print("❌ 无可用用户，退出")
        return

    # ── Fire ──────────────────────────────────────────────────
    print(f"\n开始压测...\n")
    t_start = time.monotonic()

    tasks = []
    for i, user in enumerate(users):
        # Stagger user starts
        async def run_with_delay(u=user, delay=i * stagger):
            if delay > 0:
                await asyncio.sleep(delay)
            await simulate_user(u, base_url, rounds, think_time)

        tasks.append(run_with_delay())

    await asyncio.gather(*tasks)
    t_total = time.monotonic() - t_start

    # ── Analysis ──────────────────────────────────────────────
    all_results = []
    for u in users:
        all_results.extend(u.results)

    successes = [r for r in all_results if r.status_code == 200]
    failures = [r for r in all_results if r.status_code != 200]
    latencies = [r.latency for r in successes]

    print(f"\n{'─' * 60}")
    print(f"结果汇总")
    print(f"{'─' * 60}")
    print(f"  总耗时:      {t_total:.1f}s")
    print(f"  总请求:      {len(all_results)}")
    print(f"  成功/失败:   {len(successes)}/{len(failures)}")
    print(f"  错误率:      {len(failures) / len(all_results) * 100:.1f}%")
    print(f"  实际 QPS:    {len(successes) / t_total:.1f}")

    if latencies:
        latencies.sort()
        print(f"\n  HTTP 响应延迟 (不含 LLM 生成):")
        print(f"    P50:  {latencies[len(latencies) // 2]:.3f}s")
        print(f"    P90:  {latencies[int(len(latencies) * 0.9)]:.3f}s")
        print(f"    P95:  {latencies[int(len(latencies) * 0.95)]:.3f}s")
        print(f"    P99:  {latencies[int(len(latencies) * 0.99)]:.3f}s")
        print(f"    Avg:  {statistics.mean(latencies):.3f}s")

    if failures:
        print(f"\n  错误分布:")
        status_counts: dict[int, int] = {}
        for r in failures:
            status_counts[r.status_code] = status_counts.get(r.status_code, 0) + 1
        for code, count in sorted(status_counts.items()):
            print(f"    HTTP {code}: {count}x")
        # Show first few errors
        for r in failures[:3]:
            print(f"    详情: user={r.user_idx} round={r.round_idx} {r.error[:80]}")

    # ── Per-user breakdown ────────────────────────────────────
    print(f"\n  每用户统计:")
    for u in users:
        u_latencies = [r.latency for r in u.results if r.status_code == 200]
        u_errors = sum(1 for r in u.results if r.status_code != 200)
        if u_latencies:
            print(
                f"    用户{u.idx}: "
                f"conv={u.conversation_id} "
                f"avg={statistics.mean(u_latencies):.3f}s "
                f"errors={u_errors}"
            )

    print(f"{'─' * 60}\n")


def main():
    parser = argparse.ArgumentParser(description="E2E chat API stress test")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("STRESS_BASE_URL", "https://mainapi.yisuitec.com"),
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("STRESS_TOKEN", ""),
        help="JWT access token (skip login)",
    )
    parser.add_argument("--users", type=int, default=5, help="Number of concurrent users")
    parser.add_argument("--rounds", type=int, default=3, help="Messages per user")
    parser.add_argument(
        "--think-time", type=float, default=2.0, help="Seconds between messages"
    )
    parser.add_argument(
        "--stagger", type=float, default=0.5, help="Seconds between user starts"
    )
    args = parser.parse_args()

    if not args.token:
        print("❌ 需要 --token 或设置 STRESS_TOKEN 环境变量")
        print("   获取方式: 登录前端后从浏览器 DevTools 复制 JWT token")
        return

    asyncio.run(
        run_stress(
            base_url=args.base_url,
            token=args.token,
            num_users=args.users,
            rounds=args.rounds,
            think_time=args.think_time,
            stagger=args.stagger,
        )
    )


if __name__ == "__main__":
    main()
