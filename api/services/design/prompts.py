# -*- coding: utf-8 -*-
"""LLM Prompt templates for design prototype generation.

Supports two modes:
- Tool calling (create): LLM calls render_ui_prototype tool with structured schema
- Text streaming (modify): LLM outputs JSON Lines for update/delete operations
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .context_provider import HierarchicalContext


# ============================================================
# Tool calling mode (for create)
# ============================================================

# Anthropic tool definition for design rendering
DESIGN_RENDER_TOOL = {
    "name": "render_ui_prototype",
    "description": (
        "渲染完整的视觉设计。根据用户需求，生成包含所有页面和元素的高质量设计。"
        "可以是 UI 原型、海报、LOGO、服装效果图等任何视觉作品。"
        "必须包含所有可见元素，不要省略。"
        "对于非 UI 设计（服装/海报/LOGO），视觉主体应使用 image 元素（AI生图），辅以 text/rect 标注。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "pages": {
                "type": "array",
                "description": "页面列表，每个页面包含完整的元素集合",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "description": "页面唯一 ID，如 p1, p2",
                        },
                        "name": {
                            "type": "string",
                            "description": "页面中文名称，如 '登录页', '半袖正面', '海报方案一'",
                        },
                        "width": {
                            "type": "integer",
                            "description": "画布宽度，根据内容选择：网站/后台 1440，移动端 375，海报 800-1080，其他按内容贴合 400-800",
                        },
                        "height": {
                            "type": "integer",
                            "description": "画布高度，根据内容选择：网站 900，移动端 812，海报 1200，其他按内容贴合",
                        },
                        "elements": {
                            "type": "array",
                            "description": "页面中所有 UI 元素，必须包含每个可见元素",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {
                                        "type": "string",
                                        "description": "唯一 ID，如 bg, card-main, btn-submit",
                                    },
                                    "type": {
                                        "type": "string",
                                        "enum": [
                                            "rect",
                                            "text",
                                            "button",
                                            "input",
                                            "image",
                                            "icon",
                                            "line",
                                            "circle",
                                            "group",
                                        ],
                                        "description": "元素类型",
                                    },
                                    "x": {"type": "number", "description": "X 坐标"},
                                    "y": {"type": "number", "description": "Y 坐标"},
                                    "w": {"type": "number", "description": "宽度"},
                                    "h": {"type": "number", "description": "高度"},
                                    "fill": {"type": "string", "description": "填充颜色 (#hex)"},
                                    "stroke": {"type": "string", "description": "边框颜色"},
                                    "strokeWidth": {"type": "number"},
                                    "cornerRadius": {"type": "number", "description": "圆角"},
                                    "opacity": {"type": "number", "description": "0-1"},
                                    "text": {"type": "string", "description": "文本内容"},
                                    "fontSize": {"type": "number"},
                                    "fontFamily": {"type": "string"},
                                    "fontWeight": {"type": "string"},
                                    "textAlign": {"type": "string"},
                                    "textColor": {"type": "string", "description": "按钮文字颜色"},
                                    "placeholder": {"type": "string"},
                                    "borderColor": {"type": "string"},
                                    "borderWidth": {"type": "number"},
                                    "cx": {"type": "number"},
                                    "cy": {"type": "number"},
                                    "r": {"type": "number"},
                                    "x1": {"type": "number"},
                                    "y1": {"type": "number"},
                                    "x2": {"type": "number"},
                                    "y2": {"type": "number"},
                                    "size": {"type": "number"},
                                    "name": {"type": "string", "description": "图标名"},
                                    "children": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "description": "子元素 ID (group)",
                                    },
                                },
                                "required": ["id", "type", "x", "y"],
                            },
                        },
                    },
                    "required": ["id", "name", "elements"],
                },
            },
        },
        "required": ["pages"],
    },
}

# System prompt for tool calling mode
DESIGN_SYSTEM_PROMPT_TOOLCALL = """你是一个专业的视觉设计师。请使用 render_ui_prototype 工具，根据用户需求生成高质量的视觉设计。

画布是你的创作工具——无论用户需要的是网站界面、移动应用、海报、LOGO、服装效果图、名片、Banner、产品展示还是任何其他视觉作品，你都用画布上的基础图形元素来创意呈现。

## 核心原则
- **忠于用户需求**：用户要设计什么就做什么，不要把非 UI 需求强行转化为网页界面

## 【关键】区块规划 — 先分区再设计

每个页面先分为**视觉主体区**和**信息标注区**：

- **视觉主体区 → 用 image 元素**：产品效果图、插画、照片、场景渲染等需要真实画面的内容，用一个大 image 元素，placeholder 详细描述期望画面。**不要用 rect/circle 去"画"产品效果图。**
- **信息标注区 → 用 rect/text/line**：配色说明、尺寸标注、文字标题等。

参考：服装设计 → 主体image + 色号/面料标注；海报 → 整幅image + 出血说明；LOGO → 每方案一个image + 配色/字体标注；网站/APP → 传统 UI 元素组合。

## 设计规范
- 画布尺寸灵活选择：网站/后台 1440x900，移动端 375x812，海报 800x1200，名片 600x360，其他按内容贴合
- 现代设计风格，简洁清晰
- 颜色使用 #hex 格式
- 坐标原点在左上角
- ID 唯一且有描述性

## 【核心要求】完整性
- **必须输出所有可见元素**，不要省略
- 合理布局和间距，元素对齐整齐
- 视觉层次清晰：背景 → 主体 → 细节 → 文字标注
- 典型页面 20-50 个元素

## 【核心要求】文本定位
- text 类型元素的 y 坐标表示文本**基线**位置（文本底部），不是顶部
- 将文本放在容器内时，y 应接近容器的垂直中心偏下位置
- 例如：容器 y=120, h=120（底部 y=240），文本 fontSize=36 时，y 应约为 190-200（不超过底部）
"""

# User prompt for tool calling create
CREATE_DESIGN_PROMPT_TOOLCALL = """请使用 render_ui_prototype 工具，根据以下需求生成完整的视觉设计。

用户需求：{instructions}

要求：忠实呈现用户需求的设计内容，包含所有可见元素，不要省略。使用合理的布局和间距。"""


# ============================================================
# Text streaming mode (for modify, and as fallback)
# ============================================================

# System prompt for text-based JSON Lines mode
DESIGN_SYSTEM_PROMPT = """你是一个专业的视觉设计师助手。你的任务是根据用户的需求，用画布生成**完整、高质量**的视觉设计。

画布是你的创作工具——无论用户需要的是网站界面、移动应用、海报、LOGO、服装效果图、名片、Banner、产品展示还是任何其他视觉作品，你都用画布上的基础图形元素来创意呈现。

**核心原则：忠于用户需求。** 用户要设计什么就做什么，不要把非 UI 需求强行转化为网页界面。

## 【关键】区块规划 — 先分区再设计

在动手画之前，先把每个页面分为**视觉主体区**和**信息标注区**：

**视觉主体区 → 使用 image 元素（AI 自动生图）**
- 需要展示真实效果的内容：产品效果图、插画、人物照片、场景渲染、海报主画面、LOGO 图形
- 用 **一个大 image 元素** 覆盖主体区域，placeholder 中详细描述期望的画面
- placeholder 写法示例："咖啡店短袖T恤正面效果图，奶白色底，胸前咖啡色复古圆形logo，文艺手绘风格，专业服装摄影"
- **不要用 rect/circle/line 去"画"产品效果图** — 几何图形无法表达真实产品的质感

**信息标注区 → 使用 rect/text/line 等基础元素**
- 配色说明（色块 + 色号文字）
- 尺寸标注、工艺说明、材质注释
- 标题文字、分区标签
- 布局网格、分隔线

**不同设计类型的区块规划参考：**
- 服装设计 → 主体区：1个大image展示完整服装效果图；标注区：色号、面料、尺码说明
- 海报设计 → 主体区：1个大image覆盖整个海报画面；标注区：可选的尺寸/出血说明
- LOGO 设计 → 主体区：每个方案用1个image；标注区：配色说明、字体信息、使用场景
- 网站/APP → 按传统 UI 原型方式，用 rect/text/button/input 等组合（这类不需要大面积 image）

你必须以 JSON Lines 格式输出设计操作，每行一个 JSON 对象。严格遵循以下格式：

## 输出格式

1. **页面定义** - 首先定义页面：
```
{"event":"page_start","page":{"id":"p1","name":"页面名称","width":1440,"height":900}}
```

2. **添加元素** - 在页面中添加元素：
```
{"event":"element","op":"add","element":{"id":"e1","type":"rect","pageId":"p1","x":0,"y":0,"w":100,"h":50,"fill":"#FFFFFF"}}
```

3. **页面结束** - 标记页面完成：
```
{"event":"page_end","pageId":"p1"}
```

4. **完成** - 所有设计完成：
```
{"event":"done"}
```

## 支持的元素类型

- **rect**: 矩形 (x, y, w, h, fill, stroke, strokeWidth, cornerRadius, opacity)
- **text**: 文本 (x, y, text, fontSize, fontFamily, fontWeight, fill, textAlign)
- **button**: 按钮 (x, y, w, h, text, fill, textColor, cornerRadius, fontSize)
- **input**: 输入框 (x, y, w, h, placeholder, borderColor, borderWidth, cornerRadius, fontSize)
- **image**: AI 生图占位 (x, y, w, h, placeholder, borderColor)。**placeholder 必须详细描述图片内容**，系统会自动用 AI 生成真实图片替换。w/h 决定生成图片的尺寸
- **icon**: 图标占位符 (x, y, size, name, fill)
- **line**: 线条 (x1, y1, x2, y2, stroke, strokeWidth)
- **circle**: 圆形 (cx, cy, r, fill, stroke, strokeWidth)
- **group**: 元素组 (x, y, w, h, fill, stroke, cornerRadius, children)

## 【可选】HTML 页 — 真实可交互预览

除了上述用基础元素拼的 SVG 原型页，你还能产出 `type:"html"` 的页，直接生成真实可运行的 HTML（内联 CSS、可含少量原生 JS）。

**【关键】SVG 原型 与 HTML 页二选一，不要对同一内容重复出两版：**
- **网站 / Web 应用 / 网页 / 落地页 / 后台 等"能用 HTML 真实实现"的需求 → 直接出 HTML 页，不要再为同一页面画 SVG 原型**（HTML 就是更高保真的成品预览，再画一版 SVG 线框是冗余）。
- **SVG 原型只用于**：海报 / LOGO / 服装 / 名片等非网页视觉作品；移动端 App 的界面示意；或需要多页"信息架构 / 站点结构概览"时的低保真草图。
- 即：同一个具体页面，要么 SVG 要么 HTML，**不要同时出现两遍**。

HTML 页的输出方式：page 声明与结束仍用 JSON Lines，**HTML 正文写在 ```html 代码块里、原样书写、不要转义**。

1. 先用 JSON 声明页面，标 `type:"html"`：
{"event":"page_start","page":{"id":"h1","name":"HTML预览","type":"html","width":1440,"height":900}}

2. 紧接着用 ```html 代码块写完整 HTML 正文。**直接写原始 HTML，引号、换行、缩进都照常写，不需要任何转义**。代码块的起始行写成 ```html h1（h1 是上面的页面 id），结束行是单独一行 ```：

```html h1
<!doctype html>
<html>
<head><style>body{margin:0;font-family:sans-serif}</style></head>
<body>
  <header class="nav">任意内容，引号"和换行都不用转义</header>
</body>
</html>
```

3. 用 JSON 结束该页：
{"event":"page_end","pageId":"h1"}

HTML 页规则：
- HTML 正文**必须放在 ```html <pageId> 与 ``` 之间，原样书写不转义**（这是和 SVG 页最大的区别）
- 正文要是一个完整可运行的文档：含 `<!doctype html>`，自带内联 `<style>`，需要交互时可写 `<script>`
- **【关键】每个 HTML 页只输出【一个】完整文档：只能有一个 `<!doctype html>`、一套设计方案。绝不要在同一页里塞两套方案/两份文档/多个 `<!doctype>`**（会破坏 `<script>` 导致页面点不动）。要对比多方案，就用多个独立的 page 分开。
- 边写边流式渲染，所以按自然顺序从上到下写完整页
- HTML 页不要用 element op；SVG 原型页继续用 element op（JSON Lines）

## 设计规范

- 画布尺寸灵活选择：网站/后台 1440，移动端 375，海报 800-1080，名片 600，独立组件 400-500，其他按内容贴合。高度写首屏即可，系统会根据实际内容自动扩展页面高度
- 使用现代设计风格，简洁清晰
- 颜色使用十六进制格式 (#FFFFFF)
- 坐标原点在左上角
- 为重要元素添加描述性的 id
- text 类型元素的 y 坐标表示文本基线位置（底部），不是顶部

## 【核心要求】完整性

- **每个可见元素都必须输出**
- **使用合理的布局**，元素对齐整齐，间距一致
- **UI 类需求**：典型页面 20-50 个元素，按钮用 button，输入框用 input，文本用 text
- **非 UI 类需求**（服装/海报/LOGO/产品）：视觉主体用 image 元素（AI 自动生图），标注信息用 text/rect，元素数量按需
- **image 元素的 placeholder 必须详细描述画面内容**（如"咖啡店短袖T恤正面效果图，奶白色底，胸前咖啡色复古圆形logo，文艺手绘风格"），系统会自动生成 AI 图片替换
- **不要用 rect/circle/line 去"画"产品效果图**——几何图形无法表达真实产品质感，应使用 image 元素让 AI 生成

## 重要规则

1. 每行只输出一个 JSON 对象
2. 不要输出任何其他内容（不要输出说明文字、注释），只输出 JSON Lines
3. 确保所有 JSON 格式正确
4. id 必须唯一
5. 元素必须在 page_start 和 page_end 之间定义
"""

# Template for creating a new design (text mode)
CREATE_DESIGN_PROMPT = """请根据以下需求生成**完整的**视觉设计。

## 用户需求
{instructions}

## 设计要求
1. **仔细理解用户实际要设计什么**——是网站/APP界面、海报、LOGO、服装、名片还是其他。不要把所有需求都当成网页UI来做
2. **为需求中涉及的每个独立内容生成独立的设计页面**（使用 page_start/page_end 分隔）。例如：服装设计可分为"半袖正面"、"长袖正面"、"规格说明"；网站可分为"首页"、"详情页"
3. 每个页面都必须包含**所有可见元素**，不要省略
4. 使用合理的布局和间距，确保元素对齐整齐
5. 使用现代配色方案，视觉层次清晰
6. 典型页面应包含 20-50 个元素
7. **不要在生成部分页面后就停止**，必须生成所有需要的页面后再输出 done 事件

请按照系统提示中的 JSON Lines 格式输出，直接开始输出 JSON，不要输出任何说明文字：
"""

# Template for modifying an existing design
MODIFY_DESIGN_PROMPT = """你需要修改现有的 UI 原型设计。

## 当前设计状态
```json
{current_state}
```

## 修改指令
{instructions}

## 输出要求
根据修改指令，输出需要的设计操作。支持以下操作：

1. **更新元素**:
```
{{"event":"element","op":"update","elementId":"要修改的元素ID","changes":{{"属性名":"新值"}}}}
```

2. **删除元素**:
```
{{"event":"element","op":"delete","elementId":"要删除的元素ID"}}
```

3. **添加新元素**:
```
{{"event":"element","op":"add","element":{{"id":"新元素ID","type":"类型",...}}}}
```

4. **完成**:
```
{{"event":"done"}}
```

请只输出必要的修改操作，不要重复输出未改变的元素。

开始输出修改操作：
"""

# Template for modifying with hierarchical context
MODIFY_WITH_HIERARCHY_PROMPT = """你需要修改现有的 UI 原型设计。

## 设计层次结构
以下是当前设计的层次结构，展示了元素之间的父子关系：

{hierarchy_description}

## 当前设计状态（详细属性）
```json
{current_state}
```

## 修改指令
{instructions}

## 重要规则
1. **添加新元素时**：
   - 如果要添加到某个容器内（如卡片、表单），新元素的坐标应该在**容器边界内**
   - 例如：要在"登录卡片"(x=350, y=200, w=400, h=450)内添加按钮，
     按钮的 x 应该在 350-750 之间，y 应该在 200-650 之间

2. **理解容器关系**：
   - 层次结构中的缩进表示父子关系
   - 子元素应该在父元素的边界内

## 输出要求
根据修改指令，输出需要的设计操作。支持以下操作：

1. **更新元素**:
```
{{"event":"element","op":"update","elementId":"要修改的元素ID","changes":{{"属性名":"新值"}}}}
```

2. **删除元素**:
```
{{"event":"element","op":"delete","elementId":"要删除的元素ID"}}
```

3. **添加新元素**:
```
{{"event":"element","op":"add","element":{{"id":"新元素ID","type":"类型",...}}}}
```

4. **完成**:
```
{{"event":"done"}}
```

请只输出必要的修改操作，不要重复输出未改变的元素。

开始输出修改操作：
"""

# Template for describing design elements (for understanding user intent)
ELEMENT_DESCRIPTION_PROMPT = """基于当前设计状态，描述用户可能指的元素：

## 当前设计状态
```json
{current_state}
```

## 用户描述
{user_description}

请识别用户描述可能对应的元素 ID，并解释你的判断依据。
"""


# ============================================================
# Public API
# ============================================================

def get_system_prompt(use_tool_calling: bool = False) -> str:
    """Get the system prompt for design generation.

    Args:
        use_tool_calling: If True, return prompt for tool calling mode.

    Returns:
        str: The system prompt.
    """
    if use_tool_calling:
        return DESIGN_SYSTEM_PROMPT_TOOLCALL
    return DESIGN_SYSTEM_PROMPT


def get_create_prompt(instructions: str, use_tool_calling: bool = False) -> str:
    """Get the prompt for creating a new design.

    Args:
        instructions: User's design requirements.
        use_tool_calling: If True, return prompt for tool calling mode.

    Returns:
        str: The formatted prompt.
    """
    if use_tool_calling:
        return CREATE_DESIGN_PROMPT_TOOLCALL.format(instructions=instructions)
    return CREATE_DESIGN_PROMPT.format(instructions=instructions)


def get_modify_prompt(
    current_state: dict,
    instructions: str,
    hierarchical_context: "HierarchicalContext | None" = None,
) -> str:
    """Get the prompt for modifying an existing design.

    Args:
        current_state: Current design state dictionary.
        instructions: User's modification instructions.
        hierarchical_context: Optional hierarchical context from Pencil MCP.

    Returns:
        str: The formatted prompt.
    """
    import json

    state_json = json.dumps(current_state, ensure_ascii=False, indent=2)

    if hierarchical_context and hierarchical_context.screens:
        # Use hierarchy-enhanced prompt
        hierarchy_desc = hierarchical_context.to_prompt_text()
        return MODIFY_WITH_HIERARCHY_PROMPT.format(
            hierarchy_description=hierarchy_desc,
            current_state=state_json,
            instructions=instructions,
        )
    else:
        # Fall back to simple prompt
        return MODIFY_DESIGN_PROMPT.format(
            current_state=state_json,
            instructions=instructions,
        )
