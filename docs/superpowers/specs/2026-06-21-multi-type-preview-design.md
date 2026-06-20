# 需求确认阶段「预览区多类型展示」设计

- 日期: 2026-06-21
- 范围: 本期实现 **HTML 流式预览**；3D/model 仅预留架构扩展位，**本期不实现**
- 涉及仓库: `backend`(aliyun) + `frontend`(aliyun)

## 1. 背景与现状

需求确认阶段的「预览」tab 当前只展示一种内容：**SVG 设计原型**。

现状管道(端到端)：

```
chat_tasks.py(@shared_task) 需求分析 → _pending_design_decisions.generate_prototype(:1405)
  → _handle_design_prototype(:1511) / design_prototype_task(:1663)
  → api/services/design/tools.py: design_prototype_tool(:741)
       ├ prompts.py            LLM system prompt + render_ui_prototype 工具 schema
       ├ IncrementalDesignParser(:289)  解析 LLM 流式输出 → op
       ├ state_manager.py      DesignStateManager.apply_operation 应用 op 到 {pages, elements}
       └ observability.pubsub.publish_design_operation → Centrifugo 频道 design:{sessionId}
  → 前端 api/design.ts subscribeToDesignSession 订阅
  → hooks/useDesignStream.ts 维护流式 {pages, elements}
  → pages/HomeV2/modules/tabs/tabs/preview.tsx (预览 tab)
  → components/DesignStreamViewer/DesignStreamViewer.tsx (SVG 画布 + 翻页)
  → components/DesignStreamViewer/DesignElement.tsx (switch element.type 渲染 SVG)
```

当前 element 类型(9 种, `design.ts:17` / `prompts.py:60-70` / `DesignElement.tsx:54`):
`rect | text | button | input | image | icon | line | circle | group`

## 2. 目标

在预览区支持多种展示类型，由大模型在需求确认阶段**自行判断**该生成哪几种：

- 同一任务可**同时**产出 SVG 原型 + HTML(+未来 3D)，**非互斥**，模型决定 0~N 种
- 用户在预览区**扁平翻页**切换；翻页 tab **按页类型上色**区分
- 复用现有单 session / 单 Centrifugo 频道 / 单订阅，**不拆多 session、不动频道结构**

## 3. 核心建模：page-as-view

展示类型落在 **page 粒度**。一个 `DesignSession` 的 `pages` 数组里可混合不同 `type` 的页：

- `type: svg`(默认): 内容仍是归属该 `pageId` 的 `elements`(现状不动)
- `type: html`: 内容是 `page.html`(流式累积的完整自包含 HTML 文本)
- `type: model`: 预留枚举位，本期不填

选择理由: `pages` 数组 + 翻页 UI(`DesignStreamViewer.tsx:500-539`)已现成；相比"多 session 聚合"或"新增 view 子模型"，改动最小，3D 后续按同构方式加 `type` 分支即可。

## 4. 数据契约变更

### 4.1 前端 `frontend/src/api/design.ts`

`DesignPage` 扩展(向后兼容，旧数据无 `type` 视为 svg):

```ts
export interface DesignPage {
  id: string;
  name: string;
  width: number;
  height: number;
  type?: 'svg' | 'html' | 'model';  // 默认 svg
  html?: string;                    // type=html 时累积 HTML
}
```

新增内容追加 operation 与事件类型:

```ts
export interface PageContentOperation {
  event: 'page_content';
  pageId: string;
  op: 'append';
  html: string;
}
// 并入 DesignOperation 联合类型
// DesignSSEEventType 增加 'design_page_content'
// DesignSSEHandlers 增加 onPageContent?
// dispatchCentrifugoDesignMessage 增加 case 'design_page_content'
```

### 4.2 后端 state

`DesignState` 结构不变(仍 `{pages, elements}`)，但 `page` dict 可携带 `type` 与 `html` 字段(`state_manager.py` 的 page 是松散 dict，无需迁移)。

## 5. 流式协议

SVG 页继续用现有 `element` op。HTML 页新增内容追加事件:

```
{"event":"page_start","page":{"id":"h1","name":"HTML预览","type":"html","width":1440,"height":900}}
{"event":"page_content","pageId":"h1","op":"append","html":"<片段>"}   // 逐块流式 append
{"event":"page_end","pageId":"h1"}
{"event":"done"}
```

## 6. 后端改动

### 6.1 `api/services/design/state_manager.py`
- `_apply_page_start`: 接受并存 `type` 字段(默认 svg)
- 新增 `_apply_page_content`: 把 `op.html` append 到对应 page 的 `html` 字段；`apply_operation`(:141) 路由 `event == "page_content"`
- `_apply_page_end`(:198) 与 `_maybe_expand_for_element`(:256): 自动扩高逻辑**只对 svg 页生效**(html 页高度由 iframe 决定，跳过)

### 6.2 `api/services/design/prompts.py`
- 系统提示新增: 模型可产出 `type:"html"` 的页，直接输出**完整自包含 HTML**(内联 CSS、可含少量原生 JS)
- 指导何时用 HTML(需要真实交互/高还原度)vs SVG 原型(快速视觉布局)
- HTML 页通过 `page_content` 逐块 append 输出

### 6.3 `api/services/design/tools.py`
- HTML 页走**文本流式**路径(`_stream_design_ops_text`(:603) 系)，逐块 emit `page_content` op
- SVG 页维持现有 tool-calling(:495) / 文本两种模式
- `design_prototype_tool`(:741) 中按页类型分流处理

### 6.4 AA 决策 `api/tasks/chat_tasks.py`
- 现有 `_pending_design_decisions.generate_prototype`(:1405) 决策扩展为"要生成哪些展示类型"
- 由模型判断，输出可为 0~N 种(svg / html)

## 7. 前端改动

### 7.1 `components/DesignStreamViewer/DesignStreamViewer.tsx`
- **渲染分发**(替换 :468-498 写死的 SVG canvas): 按 `currentPage.type` 分发
  - `svg`: 现有 SVG canvas(零改动)
  - `html`: 新组件 `HtmlPageRenderer`
  - `model`: 预留空分支(本期不实现)
- **page-tab 上色**(:522-539): 按 `page.type` 加 class(svg=蓝 / html=绿 / model=紫)，active 态加深
- **工具栏/stats 按 type 适配**: 缩放控件(:401-427)与 `stats`(:541-545)仅 svg 页显示；html 页显示"HTML 预览"标识

### 7.2 新组件 `components/DesignStreamViewer/HtmlPageRenderer.tsx`
- `<iframe sandbox srcdoc={page.html}>` 渲染
- **srcdoc 节流刷新**: 流式期间合批(~150ms)更新 srcdoc，避免每 chunk 重载闪烁

### 7.3 `hooks/useDesignStream.ts`
- 处理 `page_content` 事件: append 到对应 page 的 `html`

## 8. 测试

- 后端: `state_manager` 的 `page_content` append；混合类型 pages；html 页不触发自动扩高
- 前端: 渲染分发按 type 选对组件；page-tab 上色；iframe srcdoc 节流合批

## 9. 不做 (YAGNI)

- 3D/model 本期**不实现**，仅保留 `type:'model'` 枚举位 + 分发 default 分支
- 不拆多 session、不引入新子模型、不改 Centrifugo 频道结构
- 不做 feature flag / 灰度(参照项目惯例)
