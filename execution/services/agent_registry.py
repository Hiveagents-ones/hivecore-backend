# -*- coding: utf-8 -*-
"""AgentRegistry 服务 - Django Backend 适配层。

提供 Agent 注册表初始化、管理和查询功能。
"""
import logging
from pathlib import Path
from typing import Optional

from django.conf import settings

logger = logging.getLogger(__name__)


class AgentRegistryService:
    """AgentRegistry 服务类。

    负责:
    1. 初始化 Agent 注册表路径
    2. 确保核心域已注册
    3. 提供注册表查询接口
    """

    # 核心域定义 - 与 HiveCore CORE_DOMAINS 保持一致
    CORE_DOMAINS = {
        "backend": {
            "name": "backend",
            "display_name": "后端开发",
            "description": "后端服务、API、数据库开发",
            "capabilities": ["python", "java", "go", "api", "database", "sql"],
        },
        "frontend": {
            "name": "frontend",
            "display_name": "前端开发",
            "description": "Web/移动端前端开发",
            "capabilities": ["javascript", "typescript", "react", "vue", "css", "html"],
        },
        "design": {
            "name": "design",
            "display_name": "设计",
            "description": "UI/UX设计、视觉设计",
            "capabilities": ["ui", "ux", "figma", "sketch", "wireframe", "prototype"],
        },
        "qa": {
            "name": "qa",
            "display_name": "质量保证",
            "description": "测试、代码审查、质量保证",
            "capabilities": ["testing", "code_review", "automation", "security"],
        },
        "devops": {
            "name": "devops",
            "display_name": "DevOps",
            "description": "部署、运维、CI/CD",
            "capabilities": ["docker", "kubernetes", "ci_cd", "aws", "azure", "gcp"],
        },
        "architecture": {
            "name": "architecture",
            "display_name": "系统架构",
            "description": "系统设计、技术架构",
            "capabilities": ["system_design", "microservices", "distributed_systems"],
        },
        "product": {
            "name": "product",
            "display_name": "产品",
            "description": "产品设计、需求分析",
            "capabilities": ["product_management", "requirements", "user_stories", "roadmap"],
        },
        "specialist": {
            "name": "specialist",
            "display_name": "专家",
            "description": "特定领域的专家",
            "capabilities": ["expert_knowledge", "domain_expertise", "consulting"],
        },
    }

    @classmethod
    def get_registry_path(cls) -> Path:
        """获取 Agent 注册表路径。

        优先级:
        1. settings.HIVECORE_REGISTRY_PATH
        2. agentscope/deliverables/agents/registry.json
        3. deliverables/agents/registry.json (当前目录)

        Returns:
            注册表文件的绝对路径
        """
        # 1. 检查 Django settings 配置
        if hasattr(settings, 'HIVECORE_REGISTRY_PATH'):
            return Path(settings.HIVECORE_REGISTRY_PATH)

        # 2. 检查 agentscope 目录下的注册表
        # 假设 agentscope 安装在项目根目录或虚拟环境中
        import agentscope.ones as _ones
        agentscope_root = Path(_ones.__file__).parent.parent.parent
        agentscope_registry = agentscope_root / "deliverables/agents/registry.json"
        if agentscope_registry.exists():
            return agentscope_registry

        # 3. 使用当前目录下的相对路径
        return Path("deliverables/agents/registry.json").resolve()

    @classmethod
    def ensure_registry_exists(cls) -> Path:
        """确保注册表文件存在。

        如果不存在，创建一个空的注册表。

        Returns:
            注册表文件的路径
        """
        registry_path = cls.get_registry_path()
        registry_path.parent.mkdir(parents=True, exist_ok=True)

        if not registry_path.exists():
            logger.info(f"[AgentRegistryService] Creating new registry at {registry_path}")
            cls._create_empty_registry(registry_path)

        return registry_path

    @classmethod
    def _create_empty_registry(cls, registry_path: Path) -> None:
        """创建空的注册表文件。

        Args:
            registry_path: 注册表文件路径
        """
        import json
        from datetime import datetime, timezone

        empty_registry = {
            "version": "1.0.0",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "domains": {},
            "agents": {},
            "tags": {},
        }

        with open(registry_path, 'w', encoding='utf-8') as f:
            json.dump(empty_registry, f, ensure_ascii=False, indent=2)

        logger.info(f"[AgentRegistryService] Created empty registry at {registry_path}")

    @classmethod
    def ensure_core_domains(cls) -> bool:
        """确保核心域已注册。

        使用 HiveCore 的 AgentRegistry 来注册核心域。

        Returns:
            True 如果成功，False 否则
        """
        try:
            from agentscope.aa._agent_registry import get_global_registry

            registry_path = cls.get_registry_path()
            registry = get_global_registry(registry_path)

            # 注册核心域
            for domain_name, domain_config in cls.CORE_DOMAINS.items():
                if domain_name not in registry.domains:
                    registry.register_domain(
                        name=domain_config["name"],
                        display_name=domain_config["display_name"],
                        description=domain_config["description"],
                        is_core=True,
                        created_by="system",
                        capabilities=domain_config["capabilities"],
                    )
                    logger.info(f"[AgentRegistryService] Registered core domain: {domain_name}")

            # 保存注册表
            registry.save(registry_path)
            return True

        except Exception as e:
            logger.error(f"[AgentRegistryService] Failed to ensure core domains: {e}")
            return False

    @classmethod
    def register_builtin_agents(cls) -> int:
        """Register built-in agent manifests.

        Built-in expert agents have been removed. This method is kept
        for interface compatibility with initialize_registry().

        Returns:
            Always 0 — no built-in agents to register.
        """
        return 0

    @classmethod
    def initialize_registry(cls) -> dict:
        """初始化 Agent 注册表。

        执行完整的初始化流程:
        1. 确保注册表文件存在
        2. 确保核心域已注册
        3. 注册内置 Agent

        Returns:
            初始化结果字典，包含:
            - registry_path: 注册表路径
            - core_domains_registered: 核心域数量
            - builtin_agents_registered: 内置 Agent 数量
            - success: 是否成功
        """
        result = {
            "registry_path": str(cls.ensure_registry_exists()),
            "core_domains_registered": 0,
            "builtin_agents_registered": 0,
            "success": False,
        }

        try:
            # 注册核心域
            if cls.ensure_core_domains():
                result["core_domains_registered"] = len(cls.CORE_DOMAINS)

            # 注册内置 Agent
            result["builtin_agents_registered"] = cls.register_builtin_agents()

            result["success"] = True
            logger.info(f"[AgentRegistryService] Registry initialized: {result}")

        except Exception as e:
            logger.error(f"[AgentRegistryService] Failed to initialize registry: {e}")
            result["error"] = str(e)

        return result

    @classmethod
    def get_registry_for_orchestrator(cls) -> str:
        """获取 AssistantOrchestrator 使用的注册表路径。

        Returns:
            注册表路径字符串
        """
        return str(cls.ensure_registry_exists())
