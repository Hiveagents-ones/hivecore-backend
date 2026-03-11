# -*- coding: utf-8 -*-
"""IntentRequest 和 AcceptanceCriteria 适配器。

将 Django Backend 数据转换为 HiveCore 的 IntentRequest 和 AcceptanceCriteria。

注意: 只使用实际存在的数据库字段，不添加假数据。
"""
import logging
import re

logger = logging.getLogger(__name__)

# 技能关键词映射 - 用于从需求内容推断技能
# 来源: agentscope/src/agentscope/scripts/_runtime.py:87-161
_SKILL_KEYWORDS: dict[str, list[str]] = {
    "frontend": [
        "react", "vue", "angular", "html", "css", "javascript", "typescript",
        "前端", "页面", "ui", "ux", "组件", "样式", "布局", "响应式",
        "tailwind", "sass", "less", "webpack", "vite", "next.js", "nuxt",
    ],
    "backend": [
        "fastapi", "django", "flask", "express", "spring", "api", "rest",
        "后端", "服务端", "接口", "数据库", "缓存", "认证", "授权",
        "graphql", "microservice", "微服务", "node.js", "python", "java", "go",
    ],
    "database": [
        "mysql", "postgresql", "mongodb", "redis", "sqlite", "数据库",
        "sql", "nosql", "orm", "迁移", "索引", "查询", "存储",
    ],
    "testing": [
        "pytest", "jest", "cypress", "测试", "单元测试", "集成测试",
        "e2e", "test", "mock", "覆盖率", "qa", "质量",
    ],
    "devops": [
        "docker", "kubernetes", "k8s", "ci/cd", "部署", "运维",
        "aws", "azure", "gcp", "云", "容器", "监控", "日志",
    ],
    "design": [
        "figma", "sketch", "设计", "原型", "交互", "用户体验",
        "wireframe", "mockup", "视觉", "色彩", "字体",
    ],
}


def _infer_skills_and_domains(content: str) -> tuple[set[str], set[str]]:
    """从需求内容推断标签和域。

    Args:
        content: 需求内容文本

    Returns:
        (tags, domains) 元组

    来源: agentscope/src/agentscope/scripts/_runtime.py:163-183
    """
    content_lower = content.lower()
    tags: set[str] = set()
    domains: set[str] = set()

    for domain, keywords in _SKILL_KEYWORDS.items():
        if any(kw in content_lower for kw in keywords):
            domains.add(domain)
            tags.add(domain)

    # 如果没有匹配到任何域，使用通用技能
    if not tags:
        tags = {"programming", "software-engineering"}
    if not domains:
        domains = {"general"}

    return tags, domains


class AcceptanceCriteriaAdapter:
    """AcceptanceCriteria 适配器。"""

    @staticmethod
    def build_from_project(project: "Project") -> "AcceptanceCriteria":
        """从 Project 构建 AcceptanceCriteria。

        Args:
            project: Django Project 模型实例

        Returns:
            HiveCore AcceptanceCriteria 实例

        来源: agentscope/src/agentscope/ones/intent.py:42-48
        """
        from agentscope.ones.intent import AcceptanceCriteria

        # 基础验收指标 - 不添加假数据，只使用实际配置
        metrics: dict[str, float] = {"quality": 0.9}  # 默认 90% 验收阈值

        # TODO: 从 ProjectDeliveryStandard 或其他实际来源获取验收标准
        # 当前 Project 模型没有存储验收标准的位置，使用默认值

        description = "代码可运行且功能完整"

        return AcceptanceCriteria(
            description=description,
            metrics=metrics,
            sla_version="v1",
        )


class IntentRequestAdapter:
    """IntentRequest 适配器。"""

    @staticmethod
    def from_project(
        project: "Project",
        user_id: str | None = None,
        artifact_type: str | None = None,
    ) -> "IntentRequest":
        """从 Project 的数据库需求构建 IntentRequest。

        ⭐ 核心改进：从数据库读取结构化的多个需求，而不是单一文本字符串。
        这样 HiveCore 可以为每个需求创建独立的 TaskNode，分配不同的 Agent。

        Args:
            project: Django Project 模型实例
            user_id: 用户 ID
            artifact_type: 产物类型 (可选)

        Returns:
            HiveCore IntentRequest 实例，包含多个结构化需求

        来源: agentscope/src/agentscope/ones/intent.py:29-39
        """
        from agentscope.ones.intent import IntentRequest
        from agentscope.aa import Requirement as HiveCoreRequirement

        requirements: dict[str, HiveCoreRequirement] = {}
        utterance_parts: list[str] = []

        # 从数据库读取结构化需求
        # 来源: backend/api/models.py:337-384
        db_requirements = []
        if project.main_conversation:
            db_requirements = list(
                project.main_conversation.requirements.prefetch_related(
                    "delivery_standards"
                ).order_by("created_at")
            )

        if db_requirements:
            # 分离：功能需求 vs 约束/偏好
            actionable_reqs = [
                r for r in db_requirements if r.type == 'requirement'
            ]
            constraint_reqs = [
                r for r in db_requirements
                if r.type in ('constraint', 'preference')
            ]

            # 如果过滤后没有功能需求，回退：把所有记录都当 requirement
            if not actionable_reqs:
                logger.warning(
                    f"[IntentRequestAdapter] No actionable requirements "
                    f"after filtering, falling back to use all "
                    f"{len(db_requirements)} records"
                )
                actionable_reqs = db_requirements
                constraint_reqs = []

            # ✅ 只为功能需求创建 TaskNode
            for i, db_req in enumerate(actionable_reqs, 1):
                req_id = f"req-{db_req.id}"

                # 获取交付标准
                delivery_standards = [
                    ds.content
                    for ds in db_req.delivery_standards.order_by("order")
                ]

                # 从需求内容推断标签和域
                tags, domains = _infer_skills_and_domains(db_req.content)

                # 构建 notes：包含需求内容和交付标准
                notes_parts = [db_req.content]
                if delivery_standards:
                    notes_parts.append("\n\n交付标准:")
                    for ds in delivery_standards:
                        notes_parts.append(f"- {ds}")

                requirements[req_id] = HiveCoreRequirement(
                    tags=tags,
                    tools=set(),
                    domains=domains,
                    languages={"zh", "en"},
                    notes="\n".join(notes_parts),
                )

                utterance_parts.append(db_req.content)

                logger.info(
                    f"[IntentRequestAdapter] Created {req_id}: "
                    f"tags={tags}, domains={domains}, "
                    f"delivery_standards={len(delivery_standards)}"
                )

            # 约束条件追加到 utterance（作为上下文）
            if constraint_reqs:
                constraint_text = "\n".join(
                    f"[约束] {r.content}" for r in constraint_reqs
                )
                utterance_parts.append(constraint_text)
                logger.info(
                    f"[IntentRequestAdapter] Filtered "
                    f"{len(constraint_reqs)} constraints, "
                    f"kept {len(actionable_reqs)} actionable requirements"
                )

            logger.info(
                f"[IntentRequestAdapter] Created {len(requirements)} requirements "
                f"from database for project {project.id}"
            )
        else:
            # ⚠️ 回退模式：如果没有数据库需求，使用项目描述
            logger.warning(
                f"[IntentRequestAdapter] No requirements found in database "
                f"for project {project.id}, using fallback"
            )
            fallback_content = project.description or "完成项目任务"
            tags, domains = _infer_skills_and_domains(fallback_content)

            requirements["req-001"] = HiveCoreRequirement(
                tags=tags or {"programming", "software-engineering"},
                tools=set(),
                domains=domains or {"general"},
                languages={"zh", "en"},
                notes=fallback_content,
            )
            utterance_parts.append(fallback_content)

        # 将预计交付物清单追加到 utterance，作为 Agent 的参考指引
        project_deliverables = getattr(project, 'deliverables', None) or []
        if project_deliverables:
            deliverables_lines = ["\n\n预计交付物（参考指引）:"]
            for d in project_deliverables:
                name = d.get('name', '')
                fmt = d.get('format', '')
                desc = d.get('description', '')
                deliverables_lines.append(f"- {name} ({fmt}): {desc}")
            utterance_parts.append("\n".join(deliverables_lines))
            logger.info(
                f"[IntentRequestAdapter] Added {len(project_deliverables)} "
                f"deliverables as guidance for project {project.id}"
            )

        # 构建 IntentRequest
        return IntentRequest(
            user_id=user_id or f"project-{project.id}",
            utterance="\n\n".join(utterance_parts),
            project_id=str(project.id),
            notes=project.description or "",
            artifact_type=artifact_type,
            requirements=requirements,
            sandbox_decision=None,
        )

    @staticmethod
    def from_requirement(
        requirement: str,
        project: "Project",
        user_id: str | None = None,
        artifact_type: str | None = None,
    ) -> "IntentRequest":
        """从用户需求文本构建 IntentRequest（向后兼容）。

        ⚠️ 注意：此方法只创建单一 requirement，建议使用 from_project() 替代。

        Args:
            requirement: 用户需求文本
            project: Django Project 模型实例
            user_id: 用户 ID
            artifact_type: 产物类型 (可选，Project 模型暂无此字段)

        Returns:
            HiveCore IntentRequest 实例

        来源: agentscope/src/agentscope/ones/intent.py:29-39
        """
        from agentscope.ones.intent import IntentRequest
        from agentscope.aa import Requirement

        # 从需求文本推断标签和域
        tags, domains = _infer_skills_and_domains(requirement)

        default_requirement = Requirement(
            tags=tags,
            tools=set(),
            domains=domains,
            languages={"zh", "en"},
            notes=requirement,
        )

        requirements = {
            "req-001": default_requirement,
        }

        return IntentRequest(
            user_id=user_id or f"project-{project.id}",
            utterance=requirement,
            project_id=str(project.id),
            notes=project.description or "",
            artifact_type=artifact_type,
            requirements=requirements,
            sandbox_decision=None,
        )
