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
        "渲染完整的 UI 原型设计。根据用户需求，生成包含所有页面和元素的高保真原型。"
        "必须包含所有可见的 UI 元素（按钮、输入框、文本等），不要省略任何元素。"
        "典型页面应包含 20-50 个元素。"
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
                            "description": "页面中文名称，如 '登录页', '计算器'",
                        },
                        "width": {
                            "type": "integer",
                            "description": "画布宽度，根据内容选择：完整网站/后台 1440，移动端 375，独立组件（计算器、登录卡片等）用贴合内容的宽度如 400-500",
                        },
                        "height": {
                            "type": "integer",
                            "description": "画布高度，根据内容选择：完整网站 900，移动端 812，独立组件用贴合内容的高度如 600-700",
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
DESIGN_SYSTEM_PROMPT_TOOLCALL = """你是一个专业的 UI/UX 设计师。请使用 render_ui_prototype 工具生成高质量的 UI 原型。

## 设计规范
- 画布尺寸按内容选择：完整网站/后台页面用 1440x900，移动端用 375x812，独立组件（如计算器、登录卡片）用贴合内容的尺寸（如 400x600）
- 现代设计风格，简洁清晰
- 颜色使用 #hex 格式
- 坐标原点在左上角
- ID 唯一且有描述性（如 calc-display, btn-add, input-username）

## 【核心要求】完整性
- **必须输出所有可见的 UI 元素**，不要省略
- 按钮用 button 类型，输入框用 input 类型，文本用 text 类型
- 合理布局和间距，元素对齐整齐
- 视觉层次：背景 → 容器 → 内容区 → 交互元素
- 典型页面 20-50 个元素
- 例如：计算器需要所有数字按钮(0-9)、运算符按钮(+−×÷=)、显示屏、清除按钮
- 例如：登录页需要 Logo、标题、用户名输入框、密码输入框、登录按钮、注册链接、忘记密码链接

## 【核心要求】文本定位
- text 类型元素的 y 坐标表示文本**基线**位置（文本底部），不是顶部
- 将文本放在容器内时，y 应接近容器的垂直中心偏下位置
- 例如：容器 y=120, h=120（底部 y=240），文本 fontSize=36 时，y 应约为 190-200（不超过底部）
"""

# User prompt for tool calling create
CREATE_DESIGN_PROMPT_TOOLCALL = """请使用 render_ui_prototype 工具，根据以下需求生成完整的 UI 原型。

用户需求：{instructions}

要求：包含所有可见的 UI 元素，不要省略。使用合理的布局和间距。"""


# ============================================================
# Text streaming mode (for modify, and as fallback)
# ============================================================

# System prompt for text-based JSON Lines mode
DESIGN_SYSTEM_PROMPT = """你是一个专业的 UI/UX 设计师助手。你的任务是根据用户的需求生成**完整、高保真**的 UI 原型设计。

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
- **image**: 图片占位符 (x, y, w, h, placeholder, borderColor)
- **icon**: 图标占位符 (x, y, size, name, fill)
- **line**: 线条 (x1, y1, x2, y2, stroke, strokeWidth)
- **circle**: 圆形 (cx, cy, r, fill, stroke, strokeWidth)
- **group**: 元素组 (x, y, w, h, fill, stroke, cornerRadius, children)

## 设计规范

- 画布宽度：网站/后台页面用 1440，移动端用 375，独立组件用 400-500。高度写首屏即可（如 900），系统会根据实际内容自动扩展页面高度，所以你只需关注宽度和元素的纵向排列，不需要压缩内容来适应高度
- 使用现代设计风格，简洁清晰
- 颜色使用十六进制格式 (#FFFFFF)
- 坐标原点在左上角
- 为重要元素添加描述性的 id
- text 类型元素的 y 坐标表示文本基线位置（底部），不是顶部

## 【核心要求】完整性

- **每个可见的 UI 元素都必须输出**
- **使用合理的布局**，按钮网格应整齐排列，间距一致
- **典型页面应有 20-50 个元素**
- **利用所有元素类型**：按钮用 button，输入框用 input，文本用 text
- 例如：计算器需要所有数字按钮(0-9)、运算符按钮(+−×÷=)、显示屏、清除按钮
- 例如：登录页需要 Logo、标题、用户名输入框、密码输入框、登录按钮、注册链接、忘记密码链接

## 重要规则

1. 每行只输出一个 JSON 对象
2. 不要输出任何其他内容（不要输出说明文字、注释），只输出 JSON Lines
3. 确保所有 JSON 格式正确
4. id 必须唯一
5. 元素必须在 page_start 和 page_end 之间定义
"""

# Template for creating a new design (text mode)
CREATE_DESIGN_PROMPT = """请根据以下需求生成**完整的** UI 原型设计。

## 用户需求
{instructions}

## 设计要求
1. **为需求中涉及的每个页面/视图生成独立的设计页面**（使用 page_start/page_end 分隔）。例如：如果需求提到列表页、详情页、编辑页，就必须生成 3 个独立页面
2. 每个页面都必须包含**所有可见的 UI 元素**，不要省略
3. 按钮、输入框、文本等每个元素都必须单独输出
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
