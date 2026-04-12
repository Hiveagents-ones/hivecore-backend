"""Cross-domain dependency coordinator for 三省 orchestration."""
from __future__ import annotations

from ._blueprint_types import Blueprint, CrossDomainEdge

# Common cross-domain keywords used for matching inputs/outputs
_KEYWORDS: list[str] = [
    "logo",
    "品牌",
    "色值",
    "配色",
    "数据",
    "规范",
    "截图",
    "接口",
    "api",
    "API",
    "字体",
    "图标",
    "设计稿",
    "原型",
    "ui",
    "UI",
    "ux",
    "UX",
    "样式",
    "组件",
    "主题",
    "token",
    "Token",
    "schema",
    "Schema",
    "文档",
    "报告",
    "统计",
    "权限",
    "用户",
    "认证",
    "鉴权",
    "数据库",
    "存储",
    "缓存",
    "配置",
    "环境变量",
    "端口",
    "服务",
    "模型",
    "字段",
    "格式",
    "协议",
]


def _matches(input_desc: str, output_desc: str) -> bool:
    """Return True if input_desc and output_desc share meaningful overlap.

    Checks that:
    1. At least one keyword from _KEYWORDS appears in the combined text.
    2. The character overlap between the two descriptions exceeds 4 characters.

    Args:
        input_desc (`str`):
            Description of a cross-domain input requirement.
        output_desc (`str`):
            Description of a cross-domain output deliverable.

    Returns:
        `bool`:
            True if the two descriptions are considered a match.
    """
    combined = input_desc + output_desc
    combined_lower = combined.lower()

    # Check keyword presence in combined text
    keyword_found = any(kw.lower() in combined_lower for kw in _KEYWORDS)
    if not keyword_found:
        return False

    # Check character overlap between the two descriptions
    input_chars = set(input_desc)
    output_chars = set(output_desc)
    overlap = input_chars & output_chars
    # Filter out whitespace and punctuation for a more meaningful overlap count
    meaningful_overlap = {c for c in overlap if c.strip() and c not in "，。、：；！？,.;:!?()（）[]【】{}「」"}
    return len(meaningful_overlap) >= 4


class CrossDomainCoordinator:
    """Detects cross-domain dependencies between domain blueprints.

    Uses keyword matching on cross_domain_inputs/outputs to find edges
    without requiring LLM calls.
    """

    def resolve(self, blueprints: dict[str, Blueprint]) -> list[CrossDomainEdge]:
        """Resolve cross-domain dependency edges from a set of domain blueprints.

        Args:
            blueprints (`dict[str, Blueprint]`):
                Mapping from domain name to its Blueprint.

        Returns:
            `list[CrossDomainEdge]`:
                Deduplicated list of cross-domain dependency edges.
                Returns [] if fewer than 2 domains are provided.
        """
        if len(blueprints) < 2:
            return []

        # Collect all outputs: (domain, description)
        all_outputs: list[tuple[str, str]] = []
        for domain, bp in blueprints.items():
            for output_desc in bp.cross_domain_outputs:
                all_outputs.append((domain, output_desc))

        # Track seen (from_domain, to_domain) pairs for deduplication
        seen_pairs: set[tuple[str, str]] = set()
        edges: list[CrossDomainEdge] = []

        # For each domain's inputs, try to match against outputs from OTHER domains
        for to_domain, bp in blueprints.items():
            for input_desc in bp.cross_domain_inputs:
                for from_domain, output_desc in all_outputs:
                    # Skip self-edges
                    if from_domain == to_domain:
                        continue

                    if _matches(input_desc, output_desc):
                        pair = (from_domain, to_domain)
                        if pair not in seen_pairs:
                            seen_pairs.add(pair)
                            edges.append(
                                CrossDomainEdge(
                                    from_domain=from_domain,
                                    to_domain=to_domain,
                                    output_description=output_desc,
                                    input_description=input_desc,
                                )
                            )

        return edges
