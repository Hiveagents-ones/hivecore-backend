# -*- coding: utf-8 -*-
"""LLM Prompt templates for design prototype generation.

These prompts instruct the LLM to output design operations in JSON Lines format
that can be parsed and applied by DesignStateManager.
"""

# System prompt for design generation
DESIGN_SYSTEM_PROMPT = """你是一个专业的 UI/UX 设计师助手。你的任务是根据用户的需求生成高质量的 UI 原型设计。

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

- **rect**: 矩形
  - 属性: x, y, w, h, fill, stroke, strokeWidth, cornerRadius, opacity

- **text**: 文本
  - 属性: x, y, text, fontSize, fontFamily, fontWeight, fill, textAlign

- **button**: 按钮
  - 属性: x, y, w, h, text, fill, textColor, cornerRadius, fontSize

- **input**: 输入框
  - 属性: x, y, w, h, placeholder, borderColor, borderWidth, cornerRadius, fontSize

- **image**: 图片占位符
  - 属性: x, y, w, h, placeholder (描述), borderColor

- **icon**: 图标占位符
  - 属性: x, y, size, name (图标名), fill

- **line**: 线条
  - 属性: x1, y1, x2, y2, stroke, strokeWidth

- **circle**: 圆形
  - 属性: cx, cy, r, fill, stroke, strokeWidth

- **group**: 元素组
  - 属性: x, y, children (子元素ID列表)

## 设计规范

- 默认画布尺寸: 1440x900 (桌面端) 或 375x812 (移动端)
- 使用现代设计风格，简洁清晰
- 颜色使用十六进制格式 (#FFFFFF)
- 坐标原点在左上角
- 为重要元素添加描述性的 id

## 重要规则

1. 每行只输出一个 JSON 对象
2. 不要输出任何其他内容，只输出 JSON Lines
3. 确保所有 JSON 格式正确
4. id 必须唯一
5. 元素必须在 page_start 和 page_end 之间定义
"""

# Template for creating a new design
CREATE_DESIGN_PROMPT = """请根据以下需求生成 UI 原型设计：

## 用户需求
{instructions}

## 输出要求
请按照系统提示中的 JSON Lines 格式输出设计操作。

开始生成设计：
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


def get_create_prompt(instructions: str) -> str:
    """Get the prompt for creating a new design.

    Args:
        instructions: User's design requirements.

    Returns:
        str: The formatted prompt.
    """
    return CREATE_DESIGN_PROMPT.format(instructions=instructions)


def get_modify_prompt(current_state: dict, instructions: str) -> str:
    """Get the prompt for modifying an existing design.

    Args:
        current_state: Current design state dictionary.
        instructions: User's modification instructions.

    Returns:
        str: The formatted prompt.
    """
    import json

    state_json = json.dumps(current_state, ensure_ascii=False, indent=2)
    return MODIFY_DESIGN_PROMPT.format(
        current_state=state_json,
        instructions=instructions,
    )


def get_system_prompt() -> str:
    """Get the system prompt for design generation.

    Returns:
        str: The system prompt.
    """
    return DESIGN_SYSTEM_PROMPT
