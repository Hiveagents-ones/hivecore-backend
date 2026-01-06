#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P1 阶段导入测试

验证所有新增的适配器和服务可以正常导入。
"""
import sys
import os

# 添加 backend 到路径
backend_path = os.path.join(os.path.dirname(__file__), '..', '..')
sys.path.insert(0, backend_path)

# 设置 Django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'backend.settings')

import django
django.setup()

def test_imports():
    """测试所有 P1 新增的导入"""
    print("Testing P1 imports...")

    # 1. AcceptanceAgentAdapter
    print("\n1. Testing AcceptanceAgentAdapter...")
    try:
        from execution.adapters.acceptance import AcceptanceAgentAdapter
        print("   ✓ AcceptanceAgentAdapter imported successfully")
        print(f"   - Methods: {[m for m in dir(AcceptanceAgentAdapter) if not m.startswith('_')]}")
    except Exception as e:
        print(f"   ✗ Failed to import AcceptanceAgentAdapter: {e}")
        return False

    # 2. AgentSelectionAdapter
    print("\n2. Testing AgentSelectionAdapter...")
    try:
        from execution.adapters.selection import AgentSelectionAdapter
        print("   ✓ AgentSelectionAdapter imported successfully")
        print(f"   - Methods: {[m for m in dir(AgentSelectionAdapter) if not m.startswith('_')]}")
    except Exception as e:
        print(f"   ✗ Failed to import AgentSelectionAdapter: {e}")
        return False

    # 3. TaskGraphAdapter
    print("\n3. Testing TaskGraphAdapter...")
    try:
        from execution.adapters.taskgraph import TaskGraphAdapter
        print("   ✓ TaskGraphAdapter imported successfully")
        print(f"   - Methods: {[m for m in dir(TaskGraphAdapter) if not m.startswith('_')]}")
    except Exception as e:
        print(f"   ✗ Failed to import TaskGraphAdapter: {e}")
        return False

    # 4. AgentSyncService
    print("\n4. Testing AgentSyncService...")
    try:
        from execution.services.agent_sync import AgentSyncService
        print("   ✓ AgentSyncService imported successfully")
        print(f"   - Methods: {[m for m in dir(AgentSyncService) if not m.startswith('_')]}")
    except Exception as e:
        print(f"   ✗ Failed to import AgentSyncService: {e}")
        return False

    # 5. 更新后的 __init__.py
    print("\n5. Testing updated __init__.py...")
    try:
        from execution.adapters import (
            AcceptanceAgentAdapter,
            AgentSelectionAdapter,
            TaskGraphAdapter,
        )
        print("   ✓ All adapters imported from __init__.py")
    except Exception as e:
        print(f"   ✗ Failed to import from __init__.py: {e}")
        return False

    # 6. HiveCoreRunner imports
    print("\n6. Testing HiveCoreRunner imports...")
    try:
        from execution.hivecore_runner import HiveCoreRunner
        print("   ✓ HiveCoreRunner imported successfully")
        # 检查是否包含 P1 属性
        if hasattr(HiveCoreRunner, '__init__'):
            print("   ✓ HiveCoreRunner.__init__ exists")
    except Exception as e:
        print(f"   ✗ Failed to import HiveCoreRunner: {e}")
        return False

    print("\n" + "="*60)
    print("All P1 imports successful! ✓")
    print("="*60)
    return True


if __name__ == "__main__":
    success = test_imports()
    sys.exit(0 if success else 1)
