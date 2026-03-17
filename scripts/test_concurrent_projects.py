#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
并发测试脚本 - 测试 10 个简单需求项目并发执行
用于验证 Per-Tool-Call 架构下的 Worker 和 ECS 利用率
"""

import asyncio
import aiohttp
import json
import os
import time
from datetime import datetime
from collections import defaultdict

# 配置
BASE_URL = os.environ.get("BACKEND_PUBLIC_URL", "https://mainapi.yisuitec.com")  # 生产 API
# BASE_URL = "http://localhost:8000"  # 本地测试

# API Key for authentication
API_KEY = "hc_q0daxDio7FCf9Z0FmbwbwtrH3nc_SjGbJElMpfwv92A"
PROJECT_ID = 18  # 测试项目 ID

# 10 个简单的测试需求
TEST_REQUIREMENTS = [
    "创建一个 hello.py 文件，包含打印 Hello World 的函数",
    "创建一个 calculator.py 文件，实现加减乘除四个函数",
    "创建一个 fibonacci.py 文件，实现斐波那契数列生成函数",
    "创建一个 factorial.py 文件，实现阶乘计算函数",
    "创建一个 palindrome.py 文件，实现回文检测函数",
    "创建一个 prime.py 文件，实现质数判断函数",
    "创建一个 sorting.py 文件，实现冒泡排序函数",
    "创建一个 binary_search.py 文件，实现二分查找函数",
    "创建一个 string_utils.py 文件，实现字符串反转函数",
    "创建一个 list_utils.py 文件，实现列表去重函数",
]

# 存储执行结果
results = {}
timings = defaultdict(list)


async def submit_project(session, index, requirement):
    """提交单个项目执行请求"""
    url = f"{BASE_URL}/api/v1/projects/{PROJECT_ID}/execute/"
    headers = {
        "X-API-Key": API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "requirement": requirement,
        "max_rounds": 1,
        "parallel": False,
        "pr_mode": False,
    }

    start_time = time.time()
    try:
        async with session.post(url, json=payload, headers=headers) as resp:
            data = await resp.json()
            submit_time = time.time() - start_time

            # API 返回 camelCase 格式
            execution_round_id = data.get("executionRoundId") or data.get("execution_round_id")
            task_id = data.get("taskId") or data.get("task_id")

            results[index] = {
                "index": index,
                "requirement": requirement[:50] + "...",
                "execution_round_id": execution_round_id,
                "task_id": task_id,
                "submit_time": submit_time,
                "status": "submitted",
                "start_timestamp": datetime.now().isoformat(),
                "response": data,  # 保存完整响应用于调试
            }

            print(f"[{datetime.now().strftime('%H:%M:%S')}] 项目 {index+1} 提交成功: {execution_round_id[:8] if execution_round_id else 'N/A'}...")
            return data
    except Exception as e:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] 项目 {index+1} 提交失败: {e}")
        results[index] = {
            "index": index,
            "requirement": requirement[:50] + "...",
            "error": str(e),
            "status": "submit_failed",
        }
        return None


async def poll_status(session, index, execution_round_id, timeout=600):
    """轮询单个项目的执行状态"""
    url = f"{BASE_URL}/api/v1/execution/rounds/{execution_round_id}/status/"
    headers = {
        "X-API-Key": API_KEY,
    }
    start_time = time.time()
    last_status = None

    while time.time() - start_time < timeout:
        try:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    status = data.get("status")
                    phase = data.get("execution_phase", "")

                    status_display = f"{status}" + (f" ({phase})" if phase else "")
                    if status != last_status:
                        elapsed = time.time() - start_time
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] 项目 {index+1} 状态更新: {status_display} (耗时 {elapsed:.1f}s)")
                        last_status = status
                        results[index]["status"] = status
                        results[index]["phase"] = phase
                        results[index]["elapsed_seconds"] = elapsed

                    if status in ["completed", "failed", "cancelled"]:
                        results[index]["final_status"] = status
                        results[index]["total_time"] = time.time() - start_time
                        results[index]["total_tokens"] = data.get("total_tokens")
                        results[index]["total_cost_usd"] = data.get("total_cost_usd")
                        results[index]["agents_count"] = data.get("agents_count")
                        return status
                else:
                    text = await resp.text()
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] 项目 {index+1} 状态查询返回 {resp.status}: {text[:100]}")

        except Exception as e:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] 项目 {index+1} 状态查询失败: {e}")

        await asyncio.sleep(5)  # 每 5 秒轮询一次

    results[index]["status"] = "timeout"
    return "timeout"


async def run_concurrent_test():
    """运行并发测试"""
    print("=" * 60)
    print("开始 10 个项目并发测试")
    print(f"测试时间: {datetime.now().isoformat()}")
    print(f"API 地址: {BASE_URL}")
    print("=" * 60)

    overall_start = time.time()

    async with aiohttp.ClientSession() as session:
        # 阶段 1: 并发提交所有项目
        print("\n--- 阶段 1: 并发提交 10 个项目 ---")
        submit_start = time.time()

        tasks = [
            submit_project(session, i, req)
            for i, req in enumerate(TEST_REQUIREMENTS)
        ]
        submit_results = await asyncio.gather(*tasks)

        submit_time = time.time() - submit_start
        print(f"\n所有项目提交完成，耗时: {submit_time:.2f}s")

        # 阶段 2: 并发轮询所有项目状态
        print("\n--- 阶段 2: 监控执行状态 ---")
        poll_tasks = []
        for i in range(len(TEST_REQUIREMENTS)):
            r = results.get(i, {})
            execution_round_id = r.get("execution_round_id")
            if execution_round_id:
                poll_tasks.append(
                    poll_status(session, i, execution_round_id)
                )

        if poll_tasks:
            await asyncio.gather(*poll_tasks)

    overall_time = time.time() - overall_start

    # 生成报告
    print("\n" + "=" * 60)
    print("测试报告")
    print("=" * 60)

    completed = sum(1 for r in results.values() if r.get("final_status") == "completed")
    failed = sum(1 for r in results.values() if r.get("final_status") == "failed")
    timeout = sum(1 for r in results.values() if r.get("status") == "timeout")

    print(f"\n总体结果:")
    print(f"  - 成功: {completed}/10")
    print(f"  - 失败: {failed}/10")
    print(f"  - 超时: {timeout}/10")
    print(f"  - 总耗时: {overall_time:.2f}s")

    # 详细结果表格
    print(f"\n详细结果:")
    print("-" * 80)
    print(f"{'#':<3} {'状态':<12} {'耗时(s)':<10} {'Tokens':<12} {'需求':<40}")
    print("-" * 80)

    for i in range(10):
        r = results.get(i, {})
        status = r.get("final_status", r.get("status", "N/A"))
        total_time = r.get("total_time", 0)
        tokens = r.get("total_tokens", "N/A")
        req = r.get("requirement", "N/A")
        print(f"{i+1:<3} {status:<12} {total_time:<10.1f} {str(tokens):<12} {req:<40}")

    # 计算利用率相关指标
    print(f"\n利用率分析:")
    times = [r.get("total_time", 0) for r in results.values() if r.get("total_time")]
    if times:
        print(f"  - 平均执行时间: {sum(times)/len(times):.1f}s")
        print(f"  - 最短执行时间: {min(times):.1f}s")
        print(f"  - 最长执行时间: {max(times):.1f}s")

        # 如果串行执行，总时间 = sum(times)
        # 实际并发执行，总时间 = max(times) (理想情况)
        serial_time = sum(times)
        print(f"  - 串行执行预估: {serial_time:.1f}s")
        print(f"  - 实际并发耗时: {overall_time:.1f}s")
        print(f"  - 并发效率: {serial_time/overall_time:.2f}x")

    # 保存结果到文件
    report_file = f"/tmp/concurrent_test_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(report_file, "w") as f:
        json.dump({
            "timestamp": datetime.now().isoformat(),
            "overall_time": overall_time,
            "submit_time": submit_time,
            "completed": completed,
            "failed": failed,
            "timeout": timeout,
            "results": results,
        }, f, indent=2, default=str)
    print(f"\n详细报告已保存到: {report_file}")

    return results


if __name__ == "__main__":
    asyncio.run(run_concurrent_test())
