# -*- coding: utf-8 -*-
"""Stepped ReAct Executor - Per-Tool-Call 架构的核心组件。

本模块实现了分步执行 Agent 的能力，允许在工具调用时挂起 Agent，
释放 Celery Worker，等工具执行完成后再恢复。

关键设计:
- 每一步只执行一次 LLM 调用
- 如果 LLM 返回工具调用，挂起并返回工具信息
- 支持从 Checkpoint 恢复，注入工具结果后继续推理
- 使用轮次限制而非时间限制

使用方式:
    executor = SteppedReActExecutor(agent)
    result = await executor.step(input_msg=initial_msg)

    if result.status == 'need_tool_execution':
        # 保存状态，调度工具任务
        checkpoint.save(result.agent_state, result.tool_calls)
        # Worker 被释放

    # 工具完成后恢复
    executor.restore_state(checkpoint.agent_state)
    result = await executor.step(tool_results=checkpoint.tool_results)
"""
import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


class StepStatus(str, Enum):
    """单步执行的状态。"""
    NEED_TOOL_EXECUTION = "need_tool_execution"  # 需要执行工具
    COMPLETED = "completed"  # Agent 完成任务
    MAX_ITERATIONS = "max_iterations"  # 达到最大轮次
    ERROR = "error"  # 执行错误


@dataclass
class ToolCallInfo:
    """工具调用信息。"""
    id: str
    name: str
    input: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """序列化为字典。"""
        return {
            "id": self.id,
            "name": self.name,
            "input": self.input,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ToolCallInfo":
        """从字典反序列化。"""
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            input=data.get("input", {}),
        )


@dataclass
class StepResult:
    """单步执行的结果。"""
    status: StepStatus
    tool_calls: list[ToolCallInfo] = field(default_factory=list)
    response_text: str = ""
    error_message: str = ""
    current_iteration: int = 0
    # Agent 状态快照（用于 Checkpoint）
    agent_state: dict[str, Any] = field(default_factory=dict)
    # LLM 消息历史（用于恢复）
    llm_messages: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """序列化为字典。"""
        return {
            "status": self.status.value,
            "tool_calls": [tc.to_dict() for tc in self.tool_calls],
            "response_text": self.response_text,
            "error_message": self.error_message,
            "current_iteration": self.current_iteration,
            "agent_state": self.agent_state,
            "llm_messages": self.llm_messages,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StepResult":
        """从字典反序列化。"""
        return cls(
            status=StepStatus(data.get("status", "error")),
            tool_calls=[ToolCallInfo.from_dict(tc) for tc in data.get("tool_calls", [])],
            response_text=data.get("response_text", ""),
            error_message=data.get("error_message", ""),
            current_iteration=data.get("current_iteration", 0),
            agent_state=data.get("agent_state", {}),
            llm_messages=data.get("llm_messages", []),
        )


class SteppedReActExecutor:
    """分步执行 ReAct Agent 的执行器。

    这个类将 Agent 的 ReAct 循环拆分为多个单步，
    每一步只执行一次 LLM 调用，允许在工具调用时挂起。

    关键特性:
    - 单步执行：每次 step() 只调用一次 LLM
    - 挂起/恢复：在工具调用时挂起，工具完成后恢复
    - 状态序列化：支持保存和恢复执行状态
    - 轮次限制：使用 max_iterations 而非时间限制

    Attributes:
        agent: ModularAgent 实例
        max_iterations: 最大迭代轮次
        current_iteration: 当前迭代次数
        llm_messages: LLM 消息历史
        workspace_dir: 工作目录
    """

    def __init__(
        self,
        agent: Any,  # ModularAgent
        *,
        max_iterations: int = 20,
        workspace_dir: str = "/workspace",
    ) -> None:
        """初始化执行器。

        Args:
            agent: ModularAgent 实例
            max_iterations: 最大迭代轮次（默认 20，每轮约 1-5 分钟）
            workspace_dir: 工作目录
        """
        self.agent = agent
        self.max_iterations = max_iterations
        self.workspace_dir = workspace_dir

        # 执行状态
        self.current_iteration = 0
        self.llm_messages: list[dict[str, Any]] = []
        self._initialized = False

    def restore_state(
        self,
        agent_state: dict[str, Any],
        llm_messages: list[dict[str, Any]],
        current_iteration: int,
    ) -> None:
        """从 Checkpoint 恢复状态。

        Args:
            agent_state: Agent 状态字典
            llm_messages: LLM 消息历史
            current_iteration: 当前迭代次数
        """
        # 恢复 Agent 状态
        if hasattr(self.agent, 'from_dict') and agent_state:
            # 复杂恢复：使用 from_dict
            pass  # Agent 状态恢复逻辑

        self.llm_messages = llm_messages
        self.current_iteration = current_iteration
        self._initialized = True

        logger.info(
            f"[SteppedReActExecutor] State restored: iteration={current_iteration}, "
            f"messages={len(llm_messages)}"
        )

    async def step(
        self,
        input_msg: Any = None,  # Msg
        tool_results: dict[str, str] | None = None,
    ) -> StepResult:
        """执行单步推理。

        这个方法只执行一次 LLM 调用：
        - 如果 LLM 返回工具调用，返回 NEED_TOOL_EXECUTION 状态
        - 如果 LLM 返回文本响应，返回 COMPLETED 状态
        - 如果达到最大轮次，返回 MAX_ITERATIONS 状态

        Args:
            input_msg: 初始输入消息（首次调用时提供）
            tool_results: 工具执行结果（恢复时提供）
                格式: {tool_call_id: result_text}

        Returns:
            StepResult 包含执行状态和相关信息
        """
        try:
            # 1. 检查轮次限制（安全兜底，防止无限循环）
            self.current_iteration += 1
            if self.current_iteration > self.max_iterations:
                logger.warning(
                    f"[SteppedReActExecutor] Safety limit reached: "
                    f"{self.current_iteration}/{self.max_iterations} iterations. "
                    f"Agent will be stopped to prevent runaway execution."
                )
                return StepResult(
                    status=StepStatus.MAX_ITERATIONS,
                    response_text=(
                        f"[安全限制] 已执行 {self.max_iterations} 轮迭代，"
                        f"为防止异常循环已自动停止。当前工作成果已保留。"
                    ),
                    current_iteration=self.current_iteration,
                    agent_state=self._get_agent_state(),
                    llm_messages=self.llm_messages,
                )

            # 2. 初始化或恢复消息历史
            if not self._initialized:
                await self._initialize_messages(input_msg)

            # 3. 如果有工具结果，注入到消息历史
            if tool_results:
                self._inject_tool_results(tool_results)

            # 4. 调用 LLM（只调用一次）
            llm_response = await self._call_llm_once()

            # 5. 解析响应
            has_tool_calls, tool_calls, text_content = self._parse_llm_response(llm_response)

            # 6. 根据响应类型返回结果
            if has_tool_calls:
                # 有工具调用 - 挂起
                logger.info(
                    f"[SteppedReActExecutor] Tool calls detected: {[tc.name for tc in tool_calls]}"
                )

                # 将 assistant 响应添加到消息历史
                self._add_assistant_response(llm_response)

                return StepResult(
                    status=StepStatus.NEED_TOOL_EXECUTION,
                    tool_calls=tool_calls,
                    response_text=text_content,
                    current_iteration=self.current_iteration,
                    agent_state=self._get_agent_state(),
                    llm_messages=self.llm_messages,
                )
            else:
                # 纯文本响应 - 完成
                logger.info(
                    f"[SteppedReActExecutor] Text response, agent completed"
                )
                return StepResult(
                    status=StepStatus.COMPLETED,
                    response_text=text_content,
                    current_iteration=self.current_iteration,
                    agent_state=self._get_agent_state(),
                    llm_messages=self.llm_messages,
                )

        except Exception as e:
            logger.exception(f"[SteppedReActExecutor] Step failed: {e}")
            return StepResult(
                status=StepStatus.ERROR,
                error_message=str(e),
                current_iteration=self.current_iteration,
                agent_state=self._get_agent_state(),
                llm_messages=self.llm_messages,
            )

    async def _initialize_messages(self, input_msg: Any) -> None:
        """初始化 LLM 消息历史。

        Args:
            input_msg: 初始输入消息
        """
        # 构建 system prompt
        tool_ctx = self._get_tool_overview()
        system_prompt = self.agent.prompt.build_system_prompt(tool_context=tool_ctx)

        # 添加 system 消息
        if system_prompt:
            self.llm_messages.append({
                "role": "system",
                "content": system_prompt,
            })

        # 添加用户消息
        if input_msg:
            user_content = input_msg.get_text_content() if hasattr(input_msg, 'get_text_content') else str(input_msg)
            self.llm_messages.append({
                "role": "user",
                "content": user_content,
            })

        self._initialized = True
        logger.info(
            f"[SteppedReActExecutor] Messages initialized: {len(self.llm_messages)} messages"
        )

    @staticmethod
    def _extract_result_text(result: str | dict) -> str:
        """Extract plain text from a tool result.

        Tool results may be:
        - str: already text, return as-is
        - dict with 'result' key: ECS sandbox format {"type":"result","result":"..."}
        - dict with 'content' list: ToolResponse serialized format
        - dict with 'text' key: fallback serialization
        """
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            # ECS sandbox format: {"type": "result", "result": "..."}
            if "result" in result and isinstance(result["result"], str):
                return result["result"]
            # ToolResponse serialized: {"content": [{"type":"text","text":"..."}], ...}
            if "content" in result and isinstance(result["content"], list):
                parts = []
                for block in result["content"]:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(block.get("text", ""))
                if parts:
                    return "\n".join(parts)
            # Fallback serialization: {"text": "..."}
            if "text" in result and isinstance(result["text"], str):
                return result["text"]
            # Error result
            if "error" in result:
                return f"[ERROR] {result['error']}"
        return str(result)

    def _inject_tool_results(self, tool_results: dict[str, str | dict]) -> None:
        """将工具结果注入到消息历史。

        Args:
            tool_results: {tool_call_id: result_text_or_dict}
        """
        # 检查 LLM 是否支持原生 tool_result 格式
        supports_tool_result = self._supports_tool_result_format()

        if supports_tool_result:
            # 原生格式 - content 必须是 string
            results = [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": self._extract_result_text(result),
                }
                for tool_id, result in tool_results.items()
            ]
            self.llm_messages.append({
                "role": "user",
                "content": results,
            })
        else:
            # 文本格式（兼容 SiliconFlow 等）
            results_text = []
            for tool_id, result in tool_results.items():
                results_text.append(
                    f"✅ 工具结果 [{tool_id}]:\n{self._extract_result_text(result)}"
                )
            self.llm_messages.append({
                "role": "user",
                "content": "\n\n".join(results_text),
            })

        logger.info(
            f"[SteppedReActExecutor] Injected {len(tool_results)} tool results"
        )

    async def _call_llm_once(self) -> Any:
        """调用 LLM 一次。

        Returns:
            LLM 响应
        """
        if not self.agent.llm:
            raise ValueError("Agent has no LLM configured")

        # 获取工具 schema
        tool_schemas = None
        if self.agent.toolkit and hasattr(self.agent.toolkit, "get_json_schemas"):
            tool_schemas = self.agent.toolkit.get_json_schemas()

        # 调用 LLM
        response = await self.agent.llm(
            self.llm_messages,
            stream=False,
            tools=tool_schemas,
            tool_choice="auto" if tool_schemas else None,
        )

        return response

    def _parse_llm_response(self, response: Any) -> tuple[bool, list[ToolCallInfo], str]:
        """解析 LLM 响应。

        Args:
            response: LLM 响应

        Returns:
            (has_tool_calls, tool_calls, text_content)
        """
        has_tool_calls = False
        tool_calls = []
        text_content = ""

        for block in response.content:
            if isinstance(block, dict):
                if block.get("type") == "tool_use":
                    has_tool_calls = True
                    tool_calls.append(ToolCallInfo(
                        id=block.get("id", ""),
                        name=block.get("name", ""),
                        input=block.get("input", {}),
                    ))
                elif block.get("type") == "text":
                    text_content += block.get("text", "")
            elif hasattr(block, "type"):
                if block.type == "tool_use":
                    has_tool_calls = True
                    tool_calls.append(ToolCallInfo(
                        id=getattr(block, "id", ""),
                        name=getattr(block, "name", ""),
                        input=getattr(block, "input", {}),
                    ))
                elif block.type == "text":
                    text_content += getattr(block, "text", "")

        return has_tool_calls, tool_calls, text_content

    def _add_assistant_response(self, response: Any) -> None:
        """将 assistant 响应添加到消息历史。

        Args:
            response: LLM 响应
        """
        # 检查 LLM 是否支持原生 tool_use 格式
        supports_tool_use = self._supports_tool_use_format()

        if supports_tool_use:
            self.llm_messages.append({
                "role": "assistant",
                "content": list(response.content),
            })
        else:
            # 转换为文本格式
            _, tool_calls, text_content = self._parse_llm_response(response)
            parts = []
            if text_content:
                parts.append(text_content)
            for tc in tool_calls:
                parts.append(f"[调用工具: {tc.name}]\n参数: {tc.input}")
            self.llm_messages.append({
                "role": "assistant",
                "content": "\n\n".join(parts) if parts else "[Calling tools...]",
            })

    def _get_tool_overview(self) -> str:
        """获取工具概览。"""
        if not self.agent.toolkit or not getattr(self.agent.toolkit, "tools", None):
            return ""
        lines = []
        for registered in self.agent.toolkit.tools.values():
            schema = registered.json_schema.get("function", {})
            name = schema.get("name") or registered.name
            desc = schema.get("description") or ""
            lines.append(f"- {name}: {desc}")
        return "\n".join(lines)

    def _get_agent_state(self) -> dict[str, Any]:
        """获取 Agent 状态快照。"""
        try:
            if hasattr(self.agent, 'to_dict'):
                state = self.agent.to_dict()
                if state:
                    return state
        except Exception as e:
            logger.warning(f"[SteppedReActExecutor] Failed to get agent state: {e}")
        # 返回基本状态信息，确保不为空
        return {
            "agent_id": getattr(self.agent, 'agent_id', 'unknown'),
            "name": getattr(self.agent, 'name', 'unknown'),
            "iteration": self.current_iteration,
        }

    def _supports_tool_use_format(self) -> bool:
        """检查 LLM 是否支持原生 tool_use 格式。"""
        if not self.agent.llm:
            return True
        model_name = getattr(self.agent.llm, "model", "") or ""
        config_name = getattr(self.agent.llm, "config_name", "") or ""
        if "siliconflow" in config_name.lower() or "silicon" in model_name.lower():
            return False
        if hasattr(self.agent.llm, "_base_url"):
            base_url = str(getattr(self.agent.llm, "_base_url", ""))
            if "siliconflow" in base_url.lower():
                return False
        return True

    def _supports_tool_result_format(self) -> bool:
        """检查 LLM 是否支持原生 tool_result 格式。"""
        return self._supports_tool_use_format()  # 通常一致


async def execute_tool_call(
    tool_call: ToolCallInfo,
    toolkit: Any,
    workspace_dir: str = "/workspace",
) -> str:
    """执行单个工具调用。

    这个函数在 execute_tool_task Celery 任务中调用。

    Args:
        tool_call: 工具调用信息
        toolkit: Agent 的 toolkit
        workspace_dir: 工作目录

    Returns:
        工具执行结果文本
    """
    try:
        # 自动注入 workspace 参数
        tool_input = dict(tool_call.input)
        if tool_call.name in ("claude_code_edit", "claude_code_chat"):
            if "workspace" not in tool_input:
                tool_input["workspace"] = workspace_dir

        # 执行工具
        result = await toolkit.call_tool_function({
            "id": tool_call.id,
            "name": tool_call.name,
            "input": tool_input,
        })

        # 收集结果
        result_text = ""
        async for chunk in result:
            if hasattr(chunk, "content"):
                for content_block in chunk.content:
                    if isinstance(content_block, dict):
                        result_text += content_block.get("text", "")
                    elif hasattr(content_block, "text"):
                        result_text += content_block.text

        return result_text or "[Tool executed successfully]"

    except Exception as e:
        logger.exception(f"[execute_tool_call] Failed: {e}")
        return f"[Tool error: {e}]"
