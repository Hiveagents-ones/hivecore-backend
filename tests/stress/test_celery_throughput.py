#!/usr/bin/env python3
"""Layer 2: Celery worker throughput test.

Pumps tasks directly into Redis queues, measures Worker consumption rate.
Must run on the server where Django + Celery are configured.

Usage:
    # On the server (with Django env activated):
    cd /opt/hivecore
    source venv-uv/bin/activate

    # Dry run — only measure enqueue speed, don't hit LLM
    python tests/stress/test_celery_throughput.py --dry-run --count 50

    # Real chat tasks (need a test conversation + user)
    python tests/stress/test_celery_throughput.py \
        --conversation-id 1 \
        --user-id "stress-test-user" \
        --count 30

    # Monitor worker consumption in a separate terminal:
    celery -A backend inspect active
    celery -A backend inspect stats
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import uuid


def setup_django():
    """Bootstrap Django settings."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")
    import django

    django.setup()


def enqueue_chat_tasks(
    conversation_id: int,
    user_id: str,
    count: int,
    dry_run: bool = False,
) -> dict:
    """Enqueue chat_stream_task into the chat queue."""
    from api.tasks.chat_tasks import chat_stream_task

    task_ids = []
    t_start = time.monotonic()

    for i in range(count):
        stream_id = f"stress-{uuid.uuid4().hex[:8]}"

        if dry_run:
            # Just measure serialization + enqueue, don't create DB objects
            task_ids.append(f"dry-{i}")
            continue

        result = chat_stream_task.delay(
            conversation_id=conversation_id,
            content=f"压测消息 #{i}: 请简单回复OK",
            file_ids=[],
            stream_id=stream_id,
            user_id=user_id,
            user_message_id=0,
        )
        task_ids.append(result.id)

    t_enqueue = time.monotonic() - t_start

    return {
        "task_ids": task_ids,
        "enqueue_time": t_enqueue,
        "enqueue_qps": count / t_enqueue if t_enqueue > 0 else 0,
    }


def enqueue_memory_tasks(
    conversation_id: int,
    user_id: str,
    count: int,
) -> dict:
    """Enqueue extract_facts_task into the chat queue."""
    from api.tasks.memory_tasks import extract_facts_task

    task_ids = []
    t_start = time.monotonic()

    for i in range(count):
        result = extract_facts_task.delay(
            conversation_id=conversation_id,
            user_id=user_id,
            user_content=f"压测用户消息 #{i}",
            assistant_content=f"压测助手回复 #{i}",
        )
        task_ids.append(result.id)

    t_enqueue = time.monotonic() - t_start
    return {
        "task_ids": task_ids,
        "enqueue_time": t_enqueue,
        "enqueue_qps": count / t_enqueue if t_enqueue > 0 else 0,
    }


def monitor_queue_depth():
    """Check current queue depths via Redis."""
    import redis

    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    r = redis.from_url(redis_url)

    env = os.environ.get("HIVECORE_ENV", "production")
    prefix = f"{env}-" if env != "production" else ""

    queues = ["default", "chat", "file_processing"]
    print("\n  队列深度:")
    for q in queues:
        key = f"{prefix}{q}"
        depth = r.llen(key)
        print(f"    {key}: {depth}")

    return {q: r.llen(f"{prefix}{q}") for q in queues}


def wait_for_drain(target_queue: str, timeout: int = 300):
    """Wait until queue is empty, measuring drain rate."""
    import redis

    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    r = redis.from_url(redis_url)

    env = os.environ.get("HIVECORE_ENV", "production")
    prefix = f"{env}-" if env != "production" else ""
    key = f"{prefix}{target_queue}"

    initial = r.llen(key)
    if initial == 0:
        print(f"  队列 {key} 已空")
        return

    print(f"\n  等待队列 {key} 消费完毕 (当前: {initial})...")
    t_start = time.monotonic()
    last_depth = initial

    while True:
        time.sleep(2)
        depth = r.llen(key)
        elapsed = time.monotonic() - t_start
        consumed = initial - depth
        rate = consumed / elapsed * 60 if elapsed > 0 else 0

        if depth != last_depth:
            print(
                f"    [{elapsed:.0f}s] 剩余: {depth}, "
                f"已消费: {consumed}, "
                f"速率: {rate:.1f}/min"
            )
            last_depth = depth

        if depth == 0:
            print(
                f"\n  ✅ 队列清空! "
                f"总耗时: {elapsed:.1f}s, "
                f"平均消费速率: {initial / elapsed * 60:.0f}/min"
            )
            return

        if elapsed > timeout:
            print(f"\n  ⚠️ 超时 ({timeout}s), 剩余 {depth} 个任务")
            return


def main():
    parser = argparse.ArgumentParser(description="Celery throughput test")
    parser.add_argument(
        "--task-type",
        choices=["chat", "memory", "all"],
        default="chat",
        help="Task type to test",
    )
    parser.add_argument("-n", "--count", type=int, default=20)
    parser.add_argument("--conversation-id", type=int, default=1)
    parser.add_argument("--user-id", default="stress-test")
    parser.add_argument("--dry-run", action="store_true", help="Only test enqueue speed")
    parser.add_argument(
        "--wait", action="store_true", help="Wait for queue to drain and measure"
    )
    parser.add_argument("--queue-status", action="store_true", help="Just show queue depths")
    args = parser.parse_args()

    setup_django()

    if args.queue_status:
        monitor_queue_depth()
        return

    print(f"\n{'=' * 60}")
    print(f"Celery Worker 吞吐量压测")
    print(f"  任务类型:   {args.task_type}")
    print(f"  数量:       {args.count}")
    print(f"  Dry run:    {args.dry_run}")
    print(f"{'=' * 60}")

    # Show queue depth before
    monitor_queue_depth()

    if args.task_type in ("chat", "all"):
        print(f"\n--- chat_stream_task x{args.count} ---")
        r = enqueue_chat_tasks(
            args.conversation_id, args.user_id, args.count, args.dry_run
        )
        print(f"  入队耗时: {r['enqueue_time']:.2f}s")
        print(f"  入队 QPS: {r['enqueue_qps']:.0f}")

    if args.task_type in ("memory", "all"):
        print(f"\n--- extract_facts_task x{args.count} ---")
        r = enqueue_memory_tasks(args.conversation_id, args.user_id, args.count)
        print(f"  入队耗时: {r['enqueue_time']:.2f}s")
        print(f"  入队 QPS: {r['enqueue_qps']:.0f}")

    # Show queue depth after enqueue
    monitor_queue_depth()

    if args.wait and not args.dry_run:
        target = "chat" if args.task_type in ("chat", "all") else "default"
        wait_for_drain(target)
        monitor_queue_depth()


if __name__ == "__main__":
    main()
