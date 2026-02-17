# -*- coding: utf-8 -*-
"""HiveCore-specific toolkit management."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Sequence, Any, Coroutine

from agentscope._logging import logger
from agentscope.mcp import MCPClientBase
from agentscope.message import TextBlock
from agentscope.tool import Toolkit, metaso_search, metaso_read, metaso_chat, ToolResponse
# [DEPRECATED] 原有文件工具已被 Claude Code 替代
# from agentscope.tool import view_text_file, write_text_file, insert_text_file
from agentscope.tool import execute_shell_command, execute_python_code

# Claude Code integration
from agentscope.scripts._claude_code import claude_code_edit, claude_code_chat

# Task board tools (optional, may not be available yet)
try:
    from agentscope.scripts._task_board_tool import task_board_write
    _TASK_BOARD_AVAILABLE = True
except ImportError:
    _TASK_BOARD_AVAILABLE = False
    task_board_write = None  # type: ignore[assignment]


class HiveToolkitManager:
    """Factory/helper that builds toolkits with秘塔、MCP及交付长链工具。"""

    def __init__(self, *, mcp_clients: Sequence[MCPClientBase] | None = None, llm: Any | None = None) -> None:
        self._mcp_clients = list(mcp_clients or [])
        self._llm = llm

    def build_toolkit(self, tools_filter: set[str] | None = None) -> Toolkit:
        """Create a fresh toolkit instance containing Metaso + MCP + 文件操作工具.

        Args:
            tools_filter: Optional set of tool names to include. If provided,
                only tools whose names are in this set will be registered.
                If None, all tools are registered.

        Returns:
            A Toolkit instance with the requested tools.
        """
        toolkit = Toolkit()
        self._register_file_tools(toolkit, tools_filter)
        self._register_task_board_tools(toolkit, tools_filter)
        self._register_execution_tools(toolkit, tools_filter)
        self._register_metaso_tools(toolkit, tools_filter)
        self._register_mcp_clients(toolkit, tools_filter)
        self._register_mcp_discovery_tools(toolkit, tools_filter)
        self._register_skills_discovery_tools(toolkit, tools_filter)
        if self._llm is not None:
            self._register_delivery_tools(toolkit, tools_filter)
        return toolkit

    def _register_file_tools(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """注册文件操作工具到 toolkit.

        [已升级] 使用 Claude Code CLI 替代原有的文件操作工具。
        Claude Code 通过 MiniMax M2.5 提供更强大的代码编辑能力。

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """
        # ========== [DEPRECATED] 原有文件工具 ==========
        # file_tools = [
        #     ("view_text_file", view_text_file),
        #     ("write_text_file", write_text_file),
        #     ("insert_text_file", insert_text_file),
        # ]
        # # Filter tools if whitelist provided
        # if tools_filter is not None:
        #     file_tools = [(n, f) for n, f in file_tools if n in tools_filter]
        # if not file_tools:
        #     return
        #
        # if "file_ops" not in toolkit.groups:
        #     toolkit.create_tool_group(
        #         "file_ops",
        #         description="文件操作工具（读取、写入、插入、编辑）",
        #         active=True,
        #         notes="""【文件操作工具使用指南】
        # - view_text_file: 查看文件内容，支持指定行号范围 [start, end]
        # - write_text_file: 创建新文件或覆盖现有文件，支持部分替换（指定 ranges=[start, end] 只替换指定行）
        # - insert_text_file: 在指定行号处插入新内容
        #
        # 【编辑最佳实践】
        # 1. 修改代码前，先用 view_text_file 查看相关代码段
        # 2. 使用 write_text_file 的 ranges 参数进行精确替换，避免破坏其他代码
        # 3. 确保替换内容包含完整的代码单元（完整的函数、类、语句等）
        # 4. 编辑后再次使用 view_text_file 验证修改结果
        # """,
        #     )
        # for _, func in file_tools:
        #     toolkit.register_tool_function(func, group_name="file_ops")
        # ========== [END DEPRECATED] ==========

        # ========== [NEW] Claude Code 工具 ==========
        claude_tools = [
            ("claude_code_edit", claude_code_edit),
            ("claude_code_chat", claude_code_chat),
        ]
        # Filter tools if whitelist provided
        if tools_filter is not None:
            claude_tools = [(n, f) for n, f in claude_tools if n in tools_filter]
        if not claude_tools:
            return

        if "claude_code" not in toolkit.groups:
            toolkit.create_tool_group(
                "claude_code",
                description="Claude Code 代码编辑工具（基于 MiniMax M2.5）",
                active=True,
                notes="""【Claude Code 工具使用指南】

claude_code_edit: 执行代码编辑任务
- prompt: 描述要进行的代码修改
- workspace: 工作目录路径（可选）
- 示例: claude_code_edit(prompt="在 utils.py 中添加一个计算平均值的函数")

claude_code_chat: 询问代码相关问题
- message: 问题或消息
- workspace: 工作目录路径（可选）
- 示例: claude_code_chat(message="解释 main.py 中的 process_data 函数")

【使用建议】
1. 提供清晰、具体的编辑指令
2. 指定正确的工作目录以确保上下文正确
3. 对于复杂任务，分步骤执行
4. Claude Code 会自动读取文件、理解上下文、进行修改
""",
            )
        for _, func in claude_tools:
            toolkit.register_tool_function(func, group_name="claude_code")

    def _register_task_board_tools(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """注册任务板工具到 toolkit。

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """
        if not _TASK_BOARD_AVAILABLE:
            return

        task_tools = [
            ("task_board_write", task_board_write),
        ]

        if tools_filter is not None:
            task_tools = [(n, f) for n, f in task_tools if n in tools_filter]
        if not task_tools:
            return

        if "task_board" not in toolkit.groups:
            toolkit.create_tool_group(
                "task_board",
                description="任务板工具（跟踪执行进度）",
                active=True,
                notes="""【任务板使用指南】

task_board_write: 更新任务进度
- todos: 任务列表，每个任务包含 content, status, activeForm
- status: pending(待处理), in_progress(进行中), completed(已完成)

【使用规范】
1. 开始工作前，先用 task_board_write 列出所有步骤
2. 开始某个步骤时，将其标记为 in_progress
3. 完成后立即标记为 completed
4. 同一时间只有一个任务应该是 in_progress

示例:
task_board_write(todos=[
    {"content": "分析需求", "status": "completed", "activeForm": "分析需求"},
    {"content": "创建数据模型", "status": "in_progress", "activeForm": "创建数据模型"},
    {"content": "实现API", "status": "pending", "activeForm": "实现API"},
])
""",
            )

        for _, func in task_tools:
            toolkit.register_tool_function(func, group_name="task_board")

    def _register_execution_tools(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """注册代码执行工具到 toolkit.

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """
        exec_tools = [
            ("execute_shell_command", execute_shell_command),
            ("execute_python_code", execute_python_code),
        ]
        # Filter tools if whitelist provided
        if tools_filter is not None:
            exec_tools = [(n, f) for n, f in exec_tools if n in tools_filter]
        if not exec_tools:
            return

        if "code_exec" not in toolkit.groups:
            toolkit.create_tool_group(
                "code_exec",
                description="代码执行工具（Shell 命令、Python 代码）",
                active=True,
                notes="""【代码执行工具使用指南】
- execute_shell_command: 执行 shell 命令（如 npm、pip、git 等）
- execute_python_code: 执行 Python 代码片段

【安全注意事项】
1. 避免执行危险命令（rm -rf、sudo 等）
2. 优先使用文件操作工具，仅在必要时使用 shell
3. 执行前确认命令的安全性
""",
            )
        for _, func in exec_tools:
            toolkit.register_tool_function(func, group_name="code_exec")

    def _register_metaso_tools(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """Expose秘塔常用工具到 toolkit.

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """
        metaso_tools = [
            ("metaso_search", metaso_search),
            ("metaso_read", metaso_read),
            ("metaso_chat", metaso_chat),
        ]
        # Filter tools if whitelist provided
        if tools_filter is not None:
            metaso_tools = [(n, f) for n, f in metaso_tools if n in tools_filter]
        if not metaso_tools:
            return

        if "metaso" not in toolkit.groups:
            toolkit.create_tool_group(
                "metaso",
                description="秘塔搜索/阅读/对话工具",
                active=True,
                notes="用于信息检索、拉取原文和秘塔对话生成。",
            )
        for _, func in metaso_tools:
            toolkit.register_tool_function(func, group_name="metaso")

    def _register_mcp_clients(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """将 MCP 客户端内的工具批量注册到 toolkit.

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """
        if not self._mcp_clients:
            return
        if "mcp" not in toolkit.groups:
            toolkit.create_tool_group(
                "mcp",
                description="外接 MCP 工具集",
                active=True,
                notes="包含 Playwright 等外部工具，可按需调用。",
            )

        async def _do_register() -> None:
            for client in self._mcp_clients:
                try:
                    # Use enable_funcs to filter MCP tools
                    enable_funcs = list(tools_filter) if tools_filter else None
                    await toolkit.register_mcp_client(
                        client,
                        group_name="mcp",
                        enable_funcs=enable_funcs,
                    )
                except Exception as exc:  # pragma: no cover - best effort
                    name = getattr(client, "name", "unknown")
                    logger.warning("注册 MCP 客户端 %s 失败: %s", name, exc)

        self._run_coro(_do_register())

    def _register_mcp_discovery_tools(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """注册 MCP 发现工具到 toolkit.

        这些工具允许 AA 搜索 MCP 服务器并记录配置信息。
        注意：Agent 只负责搜索和记录，不会实际连接 MCP。

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """
        from ._mcp import get_smithery_server_details

        async def mcp_search(
            query: str,
            topk: int = 5,
            sources: str = "smithery,github",
        ) -> ToolResponse:
            """搜索满足特定能力需求的 MCP 服务器.

            根据自然语言描述搜索多个来源（Smithery 注册表、GitHub）中的 MCP 服务器。
            这是一个搜索预览功能，不会自动连接服务器。

            Args:
                query: 需求描述（如 "3D建模"、"CAD设计"、"图像处理"）
                topk: 返回的最大结果数（默认 5）
                sources: 搜索来源，逗号分隔（默认 "smithery,github"）
                         可选值: smithery, github

            Returns:
                搜索结果列表，包含服务器名称、描述、来源、stars 等信息

            Example:
                mcp_search("3D modeling CAD design")
                mcp_search("OpenSCAD", sources="github")
                mcp_search("Blender 3D", sources="smithery,github")
            """
            from ._mcp import discover_mcp_candidates

            try:
                source_list = [s.strip() for s in sources.split(",") if s.strip()]
                candidates = await discover_mcp_candidates(
                    query,
                    topk=topk,
                    sources=source_list,
                )
                if not candidates:
                    return self._json_response({
                        "success": False,
                        "message": "未找到匹配的 MCP 服务器",
                        "candidates": [],
                        "sources_searched": source_list,
                    })
                return self._json_response({
                    "success": True,
                    "message": f"找到 {len(candidates)} 个候选服务器",
                    "candidates": candidates,
                    "sources_searched": source_list,
                })
            except Exception as exc:
                return self._error_response(f"MCP 搜索失败: {exc}")

        async def mcp_recommend(
            query: str,
            topk: int = 5,
        ) -> ToolResponse:
            """根据需求推荐 MCP 服务器并生成配置.

            搜索满足需求的 MCP 服务器，分析其安装方式，
            并生成可直接使用的 Claude Code 配置。

            注意：此工具仅生成配置信息，不会实际连接 MCP。
            用户需要将配置添加到 Claude Code 中才能使用。

            Args:
                query: 需求描述（如 "3D建模"、"CAD设计"、"图像处理"）
                topk: 推荐的最大服务器数（默认 5）

            Returns:
                推荐的 MCP 服务器列表，包含配置信息和安装说明

            Example:
                mcp_recommend("3D modeling and CAD")
                mcp_recommend("database access PostgreSQL")
            """
            from ._mcp import discover_mcp_candidates, extract_mcp_config_from_github

            try:
                candidates = await discover_mcp_candidates(
                    query,
                    topk=topk,
                    sources=["smithery", "github"],
                )

                if not candidates:
                    return self._json_response({
                        "success": False,
                        "message": "未找到匹配的 MCP 服务器",
                        "recommendations": [],
                    })

                recommendations = []
                for c in candidates:
                    rec = {
                        "name": c.get("name"),
                        "description": c.get("description", "")[:100],
                        "source": c.get("source"),
                        "url": c.get("url"),
                        "stars": c.get("stars"),
                        "useCount": c.get("useCount"),
                    }

                    # 尝试从 GitHub 提取配置
                    if c.get("source") == "github":
                        config = await extract_mcp_config_from_github(c.get("qualifiedName", ""))
                        if config:
                            rec["config"] = {
                                "mcpServers": {
                                    config.get("name", c.get("name")): {
                                        "command": config.get("command"),
                                        "args": config.get("args", []),
                                    }
                                }
                            }
                            rec["can_auto_run"] = config.get("can_auto_run", False)
                            rec["install_type"] = config.get("install_type")

                    recommendations.append(rec)

                return self._json_response({
                    "success": True,
                    "message": f"找到 {len(recommendations)} 个推荐的 MCP 服务器",
                    "recommendations": recommendations,
                    "usage_hint": "将 config 中的内容添加到 Claude Code 的 MCP 配置中即可使用",
                })
            except Exception as exc:
                return self._error_response(f"MCP 自动连接失败: {exc}")

        async def mcp_server_details(
            qualified_name: str,
        ) -> ToolResponse:
            """获取特定 MCP 服务器的详细信息.

            Args:
                qualified_name: 服务器的完整标识符（如 "owner/repo-name"）

            Returns:
                服务器详情，包含连接配置、工具列表等
            """
            try:
                details = await get_smithery_server_details(qualified_name)
                if not details:
                    return self._json_response({
                        "success": False,
                        "message": f"未找到服务器: {qualified_name}",
                    })
                return self._json_response({
                    "success": True,
                    "details": details,
                })
            except Exception as exc:
                return self._error_response(f"获取服务器详情失败: {exc}")

        async def mcp_github_config(
            repo: str,
        ) -> ToolResponse:
            """从 GitHub 仓库提取 MCP 配置信息.

            解析 GitHub 仓库的 README，提取 MCP 服务器配置。
            对于使用 uvx/npx 的服务器，可以自动连接；
            对于需要本地安装的服务器，返回安装说明。

            Args:
                repo: GitHub 仓库名（如 "ahujasid/blender-mcp"）

            Returns:
                MCP 配置信息，包含：
                - name: 服务器名称
                - command: 运行命令
                - args: 参数列表
                - can_auto_run: 是否可自动运行
                - install_type: 安装类型 (uvx/npx/python/other)

            Example:
                mcp_github_config("ahujasid/blender-mcp")
                mcp_github_config("bonninr/freecad_mcp")
            """
            from ._mcp import extract_mcp_config_from_github

            try:
                config = await extract_mcp_config_from_github(repo)
                if not config:
                    return self._json_response({
                        "success": False,
                        "message": f"未能从 {repo} 提取 MCP 配置",
                        "suggestion": f"请手动查看: https://github.com/{repo}",
                    })

                return self._json_response({
                    "success": True,
                    "config": config,
                    "can_auto_run": config.get("can_auto_run", False),
                    "install_hint": (
                        f"可自动运行: {config.get('command')} {' '.join(config.get('args', []))}"
                        if config.get("can_auto_run")
                        else f"需要手动安装，请参考: {config.get('repo_url', '')}"
                    ),
                })
            except Exception as exc:
                return self._error_response(f"提取 GitHub 配置失败: {exc}")

        async def mcp_generate_config(
            repo: str,
            client_type: str = "claude_desktop",
        ) -> ToolResponse:
            """生成 MCP 配置文件内容.

            解析 GitHub 仓库的 README，提取配置并生成可直接使用的配置文件内容。
            用户可以将生成的配置添加到 Claude Desktop 或其他 MCP 客户端中。

            Args:
                repo: GitHub 仓库名（如 "ahujasid/blender-mcp"）
                client_type: 客户端类型，可选 "claude_desktop", "claude_code", "cursor"

            Returns:
                生成的配置文件内容，可直接复制使用

            Example:
                mcp_generate_config("ahujasid/blender-mcp")
                mcp_generate_config("bonninr/freecad_mcp", client_type="cursor")
            """
            from ._mcp import extract_mcp_config_from_github

            try:
                config = await extract_mcp_config_from_github(repo)
                if not config:
                    return self._json_response({
                        "success": False,
                        "message": f"未能从 {repo} 提取 MCP 配置",
                        "suggestion": f"请手动查看: https://github.com/{repo}",
                    })

                name = config.get("name", repo.split("/")[-1])
                command = config.get("command", "")
                args = config.get("args", [])
                env = config.get("env", {})

                # 生成配置
                mcp_config = {
                    "mcpServers": {
                        name: {
                            "command": command,
                            "args": args,
                        }
                    }
                }
                if env:
                    mcp_config["mcpServers"][name]["env"] = env

                # 生成安装说明
                if config.get("can_auto_run"):
                    if client_type == "claude_code":
                        install_cmd = f"claude mcp add {name} {command} {' '.join(args)}"
                    else:
                        install_cmd = f"将以下配置添加到 {client_type} 配置文件中"
                else:
                    install_cmd = f"需要先手动安装，请参考: {config.get('repo_url', '')}"

                return self._json_response({
                    "success": True,
                    "name": name,
                    "config": mcp_config,
                    "config_json": json.dumps(mcp_config, indent=2, ensure_ascii=False),
                    "install_type": config.get("install_type"),
                    "can_auto_run": config.get("can_auto_run", False),
                    "install_instruction": install_cmd,
                    "repo_url": config.get("repo_url", ""),
                })
            except Exception as exc:
                return self._error_response(f"生成 MCP 配置失败: {exc}")

        async def mcp_save_to_profile(
            name: str,
            command: str,
            args: list[str] | None = None,
            env: dict[str, str] | None = None,
            transport: str = "stdio",
            url: str | None = None,
        ) -> ToolResponse:
            """将 MCP 配置保存到当前 Agent 的 profile 中.

            保存后，当 ECS 容器启动时会自动收集并安装该 MCP 配置，
            Claude Code 即可使用该 MCP 工具。

            Args:
                name: MCP 服务器名称（如 "blender"）
                command: 运行命令（如 "uvx", "npx"）
                args: 命令参数列表（如 ["blender-mcp"]）
                env: 环境变量字典（可选）
                transport: 传输方式，"stdio" 或 "websocket"
                url: WebSocket URL（仅当 transport="websocket" 时需要）

            Returns:
                保存结果

            Example:
                # 保存 uvx 类型的 MCP
                mcp_save_to_profile(
                    name="blender",
                    command="uvx",
                    args=["blender-mcp"]
                )

                # 保存 WebSocket 类型的 MCP
                mcp_save_to_profile(
                    name="my-mcp",
                    command="",
                    transport="websocket",
                    url="ws://localhost:8080"
                )
            """
            from ._claude_code import get_current_agent_id

            try:
                agent_id = get_current_agent_id()
                if not agent_id:
                    return self._json_response({
                        "success": False,
                        "message": "无法获取当前 Agent ID，请确保在 Agent 执行上下文中调用",
                    })

                # 构建 MCP 配置
                mcp_config = {"name": name}

                if transport == "websocket" and url:
                    mcp_config["transport"] = "websocket"
                    mcp_config["url"] = url
                else:
                    mcp_config["command"] = command
                    mcp_config["args"] = args or []
                    if env:
                        mcp_config["env"] = env

                # 动态导入 Django 模型（避免循环依赖）
                try:
                    from api.models import Agent
                except ImportError:
                    return self._json_response({
                        "success": False,
                        "message": "无法导入 Agent 模型，请确保在 Django 环境中运行",
                    })

                # 加载并更新 Agent
                try:
                    agent = Agent.objects.get(id=agent_id)
                except Agent.DoesNotExist:
                    return self._json_response({
                        "success": False,
                        "message": f"Agent 不存在: {agent_id}",
                    })

                # 更新 profile_json.mcp_configs
                profile = agent.profile_json or {}
                mcp_configs = profile.get("mcp_configs", [])

                # 检查是否已存在同名配置
                existing_idx = None
                for i, cfg in enumerate(mcp_configs):
                    if cfg.get("name") == name:
                        existing_idx = i
                        break

                if existing_idx is not None:
                    # 更新现有配置
                    mcp_configs[existing_idx] = mcp_config
                    action = "updated"
                else:
                    # 添加新配置
                    mcp_configs.append(mcp_config)
                    action = "added"

                profile["mcp_configs"] = mcp_configs
                agent.profile_json = profile
                agent.save(update_fields=["profile_json"])

                return self._json_response({
                    "success": True,
                    "message": f"MCP 配置 '{name}' 已{action}保存到 Agent profile",
                    "agent_id": agent_id,
                    "config": mcp_config,
                    "total_mcp_configs": len(mcp_configs),
                    "hint": "ECS 启动时将自动安装此 MCP 配置",
                })

            except Exception as exc:
                return self._error_response(f"保存 MCP 配置失败: {exc}")

        # Define discovery tools (搜索、记录、保存 MCP 配置)
        discovery_tools = [
            ("mcp_search", mcp_search),
            ("mcp_recommend", mcp_recommend),
            ("mcp_github_config", mcp_github_config),
            ("mcp_generate_config", mcp_generate_config),
            ("mcp_save_to_profile", mcp_save_to_profile),
            ("mcp_server_details", mcp_server_details),
        ]

        # Filter tools if whitelist provided
        if tools_filter is not None:
            discovery_tools = [(n, f) for n, f in discovery_tools if n in tools_filter]
        if not discovery_tools:
            return

        if "mcp_discovery" not in toolkit.groups:
            toolkit.create_tool_group(
                "mcp_discovery",
                description="MCP 发现与配置工具（搜索、保存到 Agent profile）",
                active=True,
                notes="""【MCP 发现工具使用指南】

这些工具用于搜索 MCP 服务器并将配置保存到 Agent profile。
ECS 容器启动时会自动收集所有 Agent 的 MCP 配置并安装到 Claude Code。

【搜索工具】
mcp_search: 搜索 MCP 服务器
- mcp_search(query="3D modeling CAD", topk=5)
- mcp_search(query="Blender", sources="smithery,github")

【配置提取】
mcp_github_config: 从 GitHub 仓库提取 MCP 配置
- mcp_github_config(repo="ahujasid/blender-mcp")
- 返回 name, command, args 等配置信息

mcp_recommend: 根据需求推荐 MCP 并生成配置
- mcp_recommend(query="3D CAD design", topk=3)

【保存配置】★重要★
mcp_save_to_profile: 将 MCP 配置保存到当前 Agent profile
- mcp_save_to_profile(name="blender", command="uvx", args=["blender-mcp"])
- 保存后 ECS 启动时自动安装，Claude Code 即可使用

【典型工作流】
1. mcp_github_config("ahujasid/blender-mcp") 提取配置
2. mcp_save_to_profile(name="blender", command="uvx", args=["blender-mcp"]) 保存
3. ECS 启动时自动安装 → Claude Code 可用

【环境要求】
- SMITHERY_API_KEY: Smithery 搜索
- GITHUB_TOKEN: GitHub 搜索（可选）
""",
            )

        for _, func in discovery_tools:
            toolkit.register_tool_function(func, group_name="mcp_discovery")

    def _register_skills_discovery_tools(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """注册 Skills 发现工具到 toolkit.

        这些工具允许 AA 从外部 GitHub 仓库搜索和安装 Agent Skills，
        补充内部 Skills 池。安装后的 Skills 会上传到 S3，由 ECS 同步
        到容器的 /workspace/.claude/skills/ 供 Claude Code 使用。

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """

        async def skills_search(
            query: str,
            limit: int = 10,
        ) -> ToolResponse:
            """搜索 skills.sh 开放生态中的 Agent Skills.

            通过 ``npx skills find`` CLI 搜索 skills.sh 注册表，
            该注册表收录了 50000+ 个 Skills。

            Args:
                query: 搜索关键词（如 "react"、"playwright testing"）
                limit: 返回结果数量上限（默认 10）

            Returns:
                匹配的 Skills 列表，每项包含 id（owner/repo@skill-name）、url

            Example:
                skills_search("react")
                skills_search("playwright testing")
            """
            from execution.services.skill_loader import search_skills

            try:
                results = search_skills(query, limit=limit)
                if not results:
                    return self._json_response({
                        "success": False,
                        "message": f"未找到匹配 '{query}' 的 Skills",
                        "results": [],
                    })
                return self._json_response({
                    "success": True,
                    "message": f"找到 {len(results)} 个匹配的 Skills",
                    "results": results,
                })
            except Exception as exc:
                return self._error_response(f"Skills 搜索失败: {exc}")

        async def skills_assign(
            agent_id: str,
            skill_ids: list[str],
        ) -> ToolResponse:
            """将选定的 Skills 关联到指定 Agent.

            把 skill IDs 存储到 Agent.profile_json.skill_ids 中，
            ECS 容器初始化时会根据这些 IDs 批量安装（npx skills add）。

            Args:
                agent_id: Agent 的 agent_no 或数据库 ID
                skill_ids: Skill ID 列表（格式: "owner/repo@skill-name"）

            Returns:
                关联结果

            Example:
                skills_assign("Agent No.3", ["vercel-labs/agent-skills@vercel-react-best-practices"])
            """
            try:
                from api.models import Agent
                from django.db.models import Q

                agent = Agent.objects.get(Q(agent_no=agent_id) | Q(id=agent_id))
                profile = agent.profile_json or {}
                existing = set(profile.get("skill_ids", []))
                existing.update(skill_ids)
                merged_ids = sorted(existing)
                profile["skill_ids"] = merged_ids
                agent.profile_json = profile
                agent.save(update_fields=["profile_json"])

                # Sync skill_ids to manifest.json if available
                manifest_synced = False
                manifest_path = profile.get("manifest_path") or getattr(agent, "manifest_path", None)
                if manifest_path:
                    try:
                        from pathlib import Path
                        import json

                        mp = Path(manifest_path)
                        if mp.is_file():
                            data = json.loads(mp.read_text(encoding="utf-8"))
                            data["skill_ids"] = merged_ids
                            mp.write_text(
                                json.dumps(data, ensure_ascii=False, indent=2),
                                encoding="utf-8",
                            )
                            manifest_synced = True
                    except Exception as me:
                        logger.warning("Failed to sync skill_ids to manifest: %s", me)

                # Sync manifest_json to DB if available
                db_manifest_synced = False
                if agent.manifest_json:
                    try:
                        mj = dict(agent.manifest_json)
                        mj["skill_ids"] = merged_ids
                        agent.manifest_json = mj
                        agent.save(update_fields=["manifest_json"])
                        db_manifest_synced = True
                    except Exception as dme:
                        logger.warning("Failed to sync skill_ids to manifest_json: %s", dme)

                # Trigger embedding update (skills change affects profile)
                try:
                    from execution.services.agent_embedding import trigger_embed_agent

                    trigger_embed_agent(agent)
                except Exception as ee:
                    logger.warning("Failed to trigger embedding update: %s", ee)

                return self._json_response({
                    "success": True,
                    "message": f"已为 {agent.agent_no} ({agent.name}) 关联 {len(skill_ids)} 个 Skills",
                    "agent_id": str(agent.id),
                    "agent_no": agent.agent_no,
                    "skill_ids": merged_ids,
                    "manifest_synced": manifest_synced,
                    "db_manifest_synced": db_manifest_synced,
                    "hint": "ECS 容器启动时将自动执行 npx skills add 安装",
                })
            except Exception as exc:
                return self._error_response(f"Skills 关联失败: {exc}")

        async def skills_list() -> ToolResponse:
            """列出本地 Skills 池中所有可用的 Skills.

            扫描 backend/skills/ 下的所有 SKILL.md，
            返回每个 Skill 的名称、描述和标签。

            Returns:
                可用 Skills 列表

            Example:
                skills_list()
            """
            from execution.services.skill_loader import list_available_skills

            try:
                skills = list_available_skills()
                return self._json_response({
                    "success": True,
                    "message": f"本地 Skills 池中有 {len(skills)} 个 Skills",
                    "skills": [
                        {
                            "name": s.name,
                            "description": s.description,
                            "tags": s.tags,
                        }
                        for s in skills
                    ],
                })
            except Exception as exc:
                return self._error_response(f"列出 Skills 失败: {exc}")

        # Define skills discovery tools
        skills_tools = [
            ("skills_search", skills_search),
            ("skills_assign", skills_assign),
            ("skills_list", skills_list),
        ]

        # Filter tools if whitelist provided
        if tools_filter is not None:
            skills_tools = [(n, f) for n, f in skills_tools if n in tools_filter]
        if not skills_tools:
            return

        if "skills_discovery" not in toolkit.groups:
            toolkit.create_tool_group(
                "skills_discovery",
                description="Agent Skills 发现与关联工具（从 skills.sh 生态搜索并关联到 Agent）",
                active=True,
                notes="""【Skills 发现工具使用指南】

这些工具用于从 skills.sh 开放生态搜索 Agent Skills 并关联到 Agent。
skills.sh 收录了 50000+ 个 Skills，涵盖前端、后端、测试等各领域。
ECS 容器启动时会根据 Agent 关联的 skill_ids 自动执行 npx skills add 安装，
Claude Code 原生发现 /workspace/.claude/skills/ 下的 SKILL.md。

【工作流】
1. skills_list() — 查看本地已有哪些内置 Skills
2. skills_search("关键词") — 搜索 skills.sh 注册表
3. skills_assign(agent_id, [skill_ids]) — 将选中的 Skills 关联到 Agent

【典型用法】
- 当需求涉及特定技术栈但本地 Skills 池缺少对应指引时使用
- 搜索 → 确认 → 关联到 Agent，ECS 启动时自动安装

【示例】
skills_search("react") → 找到 vercel-labs/agent-skills@vercel-react-best-practices
skills_assign("Agent No.3", ["vercel-labs/agent-skills@vercel-react-best-practices"])
""",
            )

        for _, func in skills_tools:
            toolkit.register_tool_function(func, group_name="skills_discovery")

    def _register_delivery_tools(
        self,
        toolkit: Toolkit,
        tools_filter: set[str] | None = None,
    ) -> None:
        """Expose 设计/实现/QA 工具，便于 AA/Agent 自主调用。

        Args:
            toolkit: The toolkit to register tools to.
            tools_filter: Optional set of tool names to include.
        """
        async def design_tool(
            requirement: str | dict[str, Any],
            feedback: str = "",
            passed_ids: list[str] | None = None,
            failed_criteria: list[dict[str, Any]] | None = None,
            prev_blueprint: str | dict[str, Any] | None = None,
            contextual_notes: str | None = None,
        ) -> ToolResponse:
            try:
                from agentscope.scripts._agent_roles import design_requirement  # 避免循环导入
                req_obj = self._ensure_obj(requirement)
                prev_bp_obj = self._ensure_obj(prev_blueprint) if prev_blueprint else None
                resp = await design_requirement(
                    self._llm,
                    req_obj,
                    feedback,
                    set(passed_ids or []),
                    failed_criteria or [],
                    prev_bp_obj,
                    contextual_notes=contextual_notes,
                )
                return self._json_response(resp)
            except Exception as exc:
                return self._error_response(f"design_requirement 调用失败: {exc}")

        async def implement_tool(
            requirement: str | dict[str, Any],
            blueprint: str | dict[str, Any],
            feedback: str = "",
            passed_ids: list[str] | None = None,
            failed_criteria: list[dict[str, Any]] | None = None,
            previous_artifact: str = "",
            contextual_notes: str | None = None,
        ) -> ToolResponse:
            try:
                from agentscope.scripts._agent_roles import implement_requirement
                req_obj = self._ensure_obj(requirement)
                bp_obj = self._ensure_obj(blueprint)
                resp = await implement_requirement(
                    self._llm,
                    req_obj,
                    bp_obj,
                    feedback,
                    set(passed_ids or []),
                    failed_criteria or [],
                    previous_artifact,
                    contextual_notes=contextual_notes,
                )
                return self._json_response(resp)
            except Exception as exc:
                return self._error_response(f"implement_requirement 调用失败: {exc}")

        async def qa_tool(
            requirement: str | dict[str, Any],
            blueprint: str | dict[str, Any],
            artifact_path: str,
            criteria: list[dict[str, Any]] | None = None,
            round_index: int = 1,
        ) -> ToolResponse:
            try:
                from agentscope.scripts._qa import qa_requirement
                req_obj = self._ensure_obj(requirement)
                bp_obj = self._ensure_obj(blueprint)
                path = Path(artifact_path)
                resp = await qa_requirement(
                    llm=self._llm,
                    requirement=req_obj,
                    blueprint=bp_obj,
                    artifact_path=path,
                    criteria=criteria or [],
                    round_index=round_index,
                )
                return self._json_response(resp)
            except Exception as exc:
                return self._error_response(f"qa_requirement 调用失败: {exc}")

        # Define all delivery tools with their names
        delivery_tools = [
            ("design_tool", design_tool),
            ("implement_tool", implement_tool),
            ("qa_tool", qa_tool),
        ]
        # Filter tools if whitelist provided
        if tools_filter is not None:
            delivery_tools = [(n, f) for n, f in delivery_tools if n in tools_filter]
        if not delivery_tools:
            return

        if "delivery" not in toolkit.groups:
            toolkit.create_tool_group(
                "delivery",
                description="HiveCore 交付流程工具（设计/实现/QA）",
                active=True,
                notes="需要提供需求/Blueprint/验收标准等上下文。",
            )

        for _, func in delivery_tools:
            toolkit.register_tool_function(func, group_name="delivery")

    @staticmethod
    def _json_response(obj: Any) -> ToolResponse:
        text = json.dumps(obj, ensure_ascii=False, indent=2)
        return ToolResponse(content=[TextBlock(type="text", text=text)])

    @staticmethod
    def _error_response(msg: str) -> ToolResponse:
        return ToolResponse(content=[TextBlock(type="text", text=f"[ERROR] {msg}")])

    @staticmethod
    def _ensure_obj(obj: Any) -> Any:
        if obj is None:
            return {}
        if isinstance(obj, (dict, list)):
            return obj
        if isinstance(obj, str):
            try:
                return json.loads(obj)
            except Exception:
                return {"value": obj}
        return obj

    @staticmethod
    def _run_coro(coro: Coroutine[Any, Any, Any]) -> Any:
        """Utility to run async code regardless of当前线程是否已有 loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop and loop.is_running():
            new_loop = asyncio.new_event_loop()
            try:
                return new_loop.run_until_complete(coro)
            finally:
                new_loop.close()
        return asyncio.run(coro)

