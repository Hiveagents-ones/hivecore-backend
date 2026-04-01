# -*- coding: utf-8 -*-
"""Model pricing database for cost calculation.

All prices are in CNY (人民币) per 1K tokens.
"""
from __future__ import annotations

from typing import Any, Dict

# Model pricing database (CNY per 1K tokens)
# Updated: 2026-03
_MODEL_PRICING: Dict[str, Dict[str, float]] = {
    # OpenAI (官方定价 × 汇率)
    "gpt-4o": {"input_per_1k": 0.035, "output_per_1k": 0.105},
    "gpt-4o-mini": {"input_per_1k": 0.001, "output_per_1k": 0.004},
    "gpt-4-turbo": {"input_per_1k": 0.07, "output_per_1k": 0.21},
    "gpt-4": {"input_per_1k": 0.21, "output_per_1k": 0.42},
    "gpt-3.5-turbo": {"input_per_1k": 0.0035, "output_per_1k": 0.0105},
    "o1": {"input_per_1k": 0.105, "output_per_1k": 0.42},
    "o1-mini": {"input_per_1k": 0.021, "output_per_1k": 0.084},
    # Anthropic (官方定价 × 汇率)
    "claude-3-5-sonnet": {"input_per_1k": 0.021, "output_per_1k": 0.105},
    "claude-3-5-haiku": {"input_per_1k": 0.007, "output_per_1k": 0.035},
    "claude-3-opus": {"input_per_1k": 0.105, "output_per_1k": 0.525},
    "claude-3-sonnet": {"input_per_1k": 0.021, "output_per_1k": 0.105},
    "claude-3-haiku": {"input_per_1k": 0.00175, "output_per_1k": 0.00875},
    # Google (官方定价 × 汇率)
    "gemini-1.5-pro": {"input_per_1k": 0.00875, "output_per_1k": 0.035},
    "gemini-1.5-flash": {"input_per_1k": 0.000525, "output_per_1k": 0.0021},
    "gemini-2.0-flash": {"input_per_1k": 0.0007, "output_per_1k": 0.0028},
    # DashScope / Qwen (SiliconFlow CNY 定价)
    "qwen-turbo": {"input_per_1k": 0.0007, "output_per_1k": 0.0014},
    "qwen-plus": {"input_per_1k": 0.003, "output_per_1k": 0.009},
    "qwen-max": {"input_per_1k": 0.014, "output_per_1k": 0.042},
    "qwen2.5": {"input_per_1k": 0.0007, "output_per_1k": 0.0014},
    "qwen3": {"input_per_1k": 0.0007, "output_per_1k": 0.0014},
    # DashScope 百炼 (2026-03 官方定价, 元/百万token → 元/千token)
    "qwen3-coder-plus": {"input_per_1k": 0.004, "output_per_1k": 0.016},
    "qwen3.5-plus": {"input_per_1k": 0.0008, "output_per_1k": 0.0048},
    # Kimi K2.5 via DashScope (2026-03)
    "kimi-k2.5": {"input_per_1k": 0.004, "output_per_1k": 0.021},
    # DeepSeek (SiliconFlow CNY 定价)
    "deepseek-chat": {"input_per_1k": 0.001, "output_per_1k": 0.002},
    "deepseek-coder": {"input_per_1k": 0.001, "output_per_1k": 0.002},
    # Zhipu GLM (SiliconFlow CNY 定价)
    "glm-4": {"input_per_1k": 0.0015, "output_per_1k": 0.0015},
    "glm-4.7": {"input_per_1k": 0.0015, "output_per_1k": 0.0015},
    "glm-4-flash": {"input_per_1k": 0.0001, "output_per_1k": 0.0001},
    # MiniMax (官方 CNY 定价)
    "minimax-m2": {"input_per_1k": 0.002, "output_per_1k": 0.008},
    "minimax-m2.1": {"input_per_1k": 0.002, "output_per_1k": 0.008},
    "minimax-m2.5": {"input_per_1k": 0.002, "output_per_1k": 0.008},
    "MiniMax-M2.5": {"input_per_1k": 0.002, "output_per_1k": 0.008},
    "MiniMax-M2.7": {"input_per_1k": 0.002, "output_per_1k": 0.008},
    # Local models (free)
    "default_local": {"input_per_1k": 0.0, "output_per_1k": 0.0},
}


# Multimodal API pricing (per-call or per-unit billing, CNY)
# Indexed by "provider/tool_name"; switch provider by adding/removing entries.
_MULTIMODAL_PRICING: Dict[str, Dict[str, Any]] = {
    # MiniMax multimodal tools (CNY)
    "minimax/text_to_image": {"unit": "call", "cost": 0.21},
    "minimax/generate_video": {"unit": "call", "cost": 2.80},
    "minimax/text_to_audio": {"unit": "per_1k_chars", "cost": 0.014},
    "minimax/music_generation": {"unit": "call", "cost": 0.35},
    "minimax/voice_clone": {"unit": "call", "cost": 0.07},
}


# ECS Fargate pricing (ap-northeast-1, per hour, USD)
# Ref: https://aws.amazon.com/fargate/pricing/
_ECS_FARGATE_PRICING = {
    "per_vcpu_hour_usd": 0.05056,
    "per_gb_hour_usd": 0.00553,
    "cny_rate": 7.2,            # USD → CNY conversion
    "minimum_seconds": 60,      # Fargate minimum billing: 1 minute
}

# Task definition profiles: maps task-def name to (vCPU, memory_gb)
_ECS_TASK_PROFILES: Dict[str, Dict[str, float]] = {
    "hivecore-orchestrator": {"vcpu": 2.0, "memory_gb": 8.0},
    "hivecore-agent": {"vcpu": 1.0, "memory_gb": 4.0},
}


def calculate_ecs_cost(
    duration_seconds: float,
    task_definition: str = "hivecore-orchestrator",
) -> float:
    """Calculate ECS Fargate cost for a container execution.

    Args:
        duration_seconds (`float`):
            Duration of the container execution in seconds.
        task_definition (`str`):
            ECS task definition name to look up CPU/memory profile.

    Returns:
        `float`:
            Estimated cost in CNY.
    """
    if duration_seconds <= 0:
        return 0.0

    pricing = _ECS_FARGATE_PRICING
    profile = _ECS_TASK_PROFILES.get(
        task_definition,
        _ECS_TASK_PROFILES["hivecore-orchestrator"],
    )

    # Fargate bills per-second with 1 minute minimum
    billable_seconds = max(duration_seconds, pricing["minimum_seconds"])
    billable_hours = billable_seconds / 3600

    cost_usd = (
        profile["vcpu"] * pricing["per_vcpu_hour_usd"] * billable_hours
        + profile["memory_gb"] * pricing["per_gb_hour_usd"] * billable_hours
    )

    return cost_usd * pricing["cny_rate"]


def calculate_multimodal_cost(
    provider: str,
    tool_name: str,
    char_count: int = 0,
) -> float:
    """Calculate cost for a multimodal API call.

    Args:
        provider (`str`):
            Provider name (e.g. "minimax").
        tool_name (`str`):
            Tool/API name (e.g. "text_to_image").
        char_count (`int`):
            Character count, used for per_1k_chars billing.

    Returns:
        `float`:
            Estimated cost in CNY. Returns 0.0 if tool not found.
    """
    key = f"{provider}/{tool_name}"
    pricing = _MULTIMODAL_PRICING.get(key)
    if not pricing:
        return 0.0

    if pricing["unit"] == "call":
        return pricing["cost"]
    elif pricing["unit"] == "per_1k_chars":
        return char_count * pricing["cost"] / 1000
    return 0.0


def get_model_pricing(model_name: str) -> Dict[str, float]:
    """Get pricing for a model.

    Supports exact match, prefix match, and local model detection.

    Args:
        model_name (`str`):
            The model name to look up.

    Returns:
        `Dict[str, float]`:
            Dictionary with 'input_per_1k' and 'output_per_1k' keys (CNY).
    """
    # Normalize model name
    model_lower = model_name.lower()

    # Exact match
    if model_name in _MODEL_PRICING:
        return _MODEL_PRICING[model_name]

    # Case-insensitive exact match
    for key, pricing in _MODEL_PRICING.items():
        if key.lower() == model_lower:
            return pricing

    # Prefix match (e.g., "gpt-4o-2024-08-06" matches "gpt-4o")
    for key, pricing in _MODEL_PRICING.items():
        if model_lower.startswith(key.lower()):
            return pricing

    # Contains match for common model families
    model_families = [
        ("gpt-4o-mini", "gpt-4o-mini"),
        ("gpt-4o", "gpt-4o"),
        ("gpt-4-turbo", "gpt-4-turbo"),
        ("gpt-4", "gpt-4"),
        ("gpt-3.5", "gpt-3.5-turbo"),
        ("claude-3-5-sonnet", "claude-3-5-sonnet"),
        ("claude-3-opus", "claude-3-opus"),
        ("claude-3-sonnet", "claude-3-sonnet"),
        ("claude-3-haiku", "claude-3-haiku"),
        ("gemini-1.5-pro", "gemini-1.5-pro"),
        ("gemini-1.5-flash", "gemini-1.5-flash"),
        ("gemini-2.0", "gemini-2.0-flash"),
        ("qwen", "qwen2.5"),
        ("deepseek", "deepseek-chat"),
        ("glm-4", "glm-4"),
        ("glm", "glm-4"),
        ("minimax", "minimax-m2.5"),
    ]

    for pattern, pricing_key in model_families:
        if pattern in model_lower:
            return _MODEL_PRICING[pricing_key]

    # Local model detection
    local_indicators = ["ollama", "llama", "local", "localhost"]
    if any(indicator in model_lower for indicator in local_indicators):
        return _MODEL_PRICING["default_local"]

    # Default to gpt-4o-mini pricing (conservative estimate)
    return _MODEL_PRICING["gpt-4o-mini"]


def calculate_cost(
    input_tokens: int,
    output_tokens: int,
    model_name: str,
) -> float:
    """Calculate the cost of an LLM call.

    Args:
        input_tokens (`int`):
            Number of input tokens.
        output_tokens (`int`):
            Number of output tokens.
        model_name (`str`):
            The model used.

    Returns:
        `float`:
            Estimated cost in CNY.
    """
    pricing = get_model_pricing(model_name)
    return (
        input_tokens * pricing["input_per_1k"] / 1000
        + output_tokens * pricing["output_per_1k"] / 1000
    )
