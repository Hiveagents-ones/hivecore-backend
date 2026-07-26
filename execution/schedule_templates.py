"""Operational-scenario presets for :class:`execution.models.ScheduledRound`.

This module holds the curated catalogue of recurring-execution templates
surfaced in the schedule settings card ("从模板创建"). Each template is a
plain dict whose ``requirement_template`` is fed verbatim as an execution
round's ``requirement_text`` on every firing, so the copy is written to be
concrete and directly actionable by the specialist agents.

Templates are static (not tenant-scoped) and exposed read-only via
``ScheduledRoundViewSet.templates``. The public field set is exactly
``{key, name, description, requirement_template, interval_minutes, options}``;
per-template English notes below document each preset's operational intent.

Interval reference: 1440 = daily, 10080 = weekly. All intervals stay at or
above the backend's 30-minute floor (see ScheduledRoundSerializer).
"""

# ---------------------------------------------------------------------------
# weekly-report — Recurring business review.
# Fires once a week to produce a single self-contained Markdown report that a
# non-technical operator can read directly. A document-type deliverable; no
# extra options are needed.
# ---------------------------------------------------------------------------
_WEEKLY_REPORT = {
    "key": "weekly-report",
    "name": "每周经营周报",
    "description": "每周自动生成一份结构化经营周报文档:本周数据回顾、异动分析、下周建议。",
    "requirement_template": (
        "基于本项目当前的数据与上下文,产出一份结构化的《本周经营周报》,"
        "以单个 Markdown 文档交付(例如 weekly-report.md)。周报须包含以下章节:\n"
        "1. 本周数据回顾:汇总本周核心指标(如访问量、转化、关键业务数据等,"
        "以项目实际可获得的数据为准),用表格列出本周值、上周值与环比变化。\n"
        "2. 异动分析:识别本周出现明显波动的指标,逐条分析可能原因"
        "(结合已知的产品动作、外部因素或数据链路问题)。\n"
        "3. 下周建议:基于回顾与分析给出 3-5 条具体、可执行的下周行动建议,"
        "每条注明预期收益与负责方向。\n"
        "交付要求:结论先行、语言简洁、数据可追溯;不要编造无法从项目上下文"
        "获得的数据,缺失的数据请显式标注「数据缺失」。"
    ),
    "interval_minutes": 10080,
    "options": {},
}

# ---------------------------------------------------------------------------
# daily-inspection — Daily site health check.
# Fires daily to verify availability / page integrity / obvious defects and
# emit an inspection report. On user-impacting severe anomalies the agent must
# escalate through the P3 ``request_confirmation`` gate rather than acting
# unilaterally on the live site.
# ---------------------------------------------------------------------------
_DAILY_INSPECTION = {
    "key": "daily-inspection",
    "name": "每日站点巡检",
    "description": "每天巡检站点可用性、页面完整性与明显异常,产出巡检报告;发现严重异常会先请你确认。",
    "requirement_template": (
        "对本项目已部署的站点进行一次每日巡检,检查以下方面并产出一份"
        "《每日巡检报告》(Markdown):\n"
        "1. 可用性:首页及关键页面能否正常访问(HTTP 状态、是否加载成功)。\n"
        "2. 页面完整性:关键页面核心元素是否齐全(导航、主要内容区、关键按钮/表单),"
        "有无明显排版错乱或资源加载失败(图片、样式、脚本 404)。\n"
        "3. 明显异常:是否存在报错信息、空白页、死链、控制台严重错误等"
        "影响用户使用的问题。\n"
        "报告须逐项列出检查项、状态(正常/异常)与证据说明。\n"
        "若发现影响用户使用的严重异常(如站点无法访问、关键功能不可用、大面积报错),"
        "请使用 request_confirmation 工具向用户清晰说明异常情况与影响范围,"
        "并请求用户确认后续处置方式(例如是否需要立即介入修复);"
        "在未获确认前,不要自行对线上做出更改。"
    ),
    "interval_minutes": 1440,
    "options": {},
}

# ---------------------------------------------------------------------------
# periodic-update — Recurring content refresh.
# Fires daily to refresh a batch of live content. Because this preset mutates
# production, publishing is gated behind ``request_confirmation`` — the agent
# must show a change summary and obtain approval before applying it. Capped at
# two inner rounds so a refresh cannot spiral.
# ---------------------------------------------------------------------------
_PERIODIC_UPDATE = {
    "key": "periodic-update",
    "name": "定期内容上新",
    "description": "定期按项目上下文更新一批线上内容(公告/推荐位/文案);发布前会先向你展示变更摘要并请你确认。",
    "requirement_template": (
        "根据本项目的上下文与近期需要,更新一批线上内容"
        "(例如首页公告、推荐位、活动文案、banner 等,以项目实际结构为准)。"
        "工作步骤:\n"
        "1. 梳理当前线上内容中适合更新或已过时的部分,确定本次要上新/调整的具体条目。\n"
        "2. 依据项目风格与既有规范撰写或调整对应内容,保持文案风格一致、信息准确。\n"
        "3. 本任务涉及对线上内容的修改,在正式发布前必须使用 request_confirmation 工具,"
        "向用户展示本次变更摘要(改动位置、原内容与新内容对照、预期影响),"
        "并在获得用户确认后再实施发布;未获确认不得改动线上内容。\n"
        "交付时附上本次变更清单,说明每处改动的内容与位置。\n"
        "4. 发布完成后,按平台规则在 /workspace/shared/"
        "execution_evidence.json 登记本次动作的可验证证据"
        "(verify 用 http 断言:上线页面 URL + 新内容应包含的文本),"
        "验收器会机械校验证据。"
    ),
    "interval_minutes": 1440,
    "options": {"max_rounds": 2},
}

SCHEDULE_TEMPLATES = [
    _WEEKLY_REPORT,
    _DAILY_INSPECTION,
    _PERIODIC_UPDATE,
]
