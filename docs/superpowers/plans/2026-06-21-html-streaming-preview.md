# HTML 流式预览 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在需求确认阶段的预览区，新增"HTML 流式生成预览"作为与现有 SVG 原型并列、非互斥的展示类型，模型在生成流里自行决定产出哪几种、各几页。

**Architecture:** 采用 page-as-view——同一 `DesignSession` 的 `pages` 数组里混合不同 `type`(svg/html) 的页，扁平翻页、页签按类型上色。复用现有 text-streaming(JSON Lines) 管道：LLM 在同一流里对 HTML 页输出 `page_start{type:html}` + 多个 `page_content{op:append}` op，现有消费循环(`apply_operation`+`publish_design_operation`)直接处理，前端经现有 `design_operation` 通道收到后追加渲染。

**Tech Stack:** Django + Celery + anthropic SDK(text stream) + Centrifugo(后端); React + TypeScript + Vite + vitest + @testing-library/react(前端)

**Spec:** `backend/docs/superpowers/specs/2026-06-21-multi-type-preview-design.md`

---

## 关键事实(已核对源码，防幻觉)

- `design_prototype_tool`(tools.py:741) 已默认走 `_stream_design_ops_text`(:603)，**不是** tool-calling(:825 注释)。HTML 页只需在同一 JSON Lines 流里出现。
- 消费循环(tools.py:~895-980) 对每个 op: `state_manager.apply_operation(op)` → `publish_design_operation` → `yield ToolResponse`。仅 `element/add` 额外触发 redis 写 + image-gen。`page_content` 自动走通用路径，**tools.py 无需改动**。
- `publish_design_operation`(pubsub.py:1622) 对非 page_start/end/done 的 op 一律发 `design_operation` SSE 事件 → 前端 `subscribeToDesignSession`(design.ts:412) dispatch 到 `onOperation` → `useDesignStream`(useDesignStream.ts:302) 调 `applyOperation`(:77)。**无需新增 SSE 事件类型**。
- `_apply_page_start`(state_manager.py:157) 把**整个 page dict** 存入 `state.pages`，故 text 模式下 `type`/`html` 字段天然保留，page_start 无需改。
- HTML 页无 element，`_apply_page_end`(:198) 的 max_bottom 自动为 0、`_maybe_expand_for_element`(:256) 不会被触发，故扩高逻辑对 HTML 页天然无副作用，无需 guard。
- 前端 `applyOperation`(useDesignStream.ts:77) 是模块私有函数，经 `useLocalDesignState`(:413) 暴露的 `applyOp` 可单测。
- **决策落点(对应 spec §6.4)**：`chat_tasks.py:1405` 的 `generate_prototype` 仅作"是否进入可视化生成"的总开关，**保持不变**；"产出哪些展示类型(svg/html、各几页)"下放给生成 LLM 的 prompt(Task 2) 自行判断，符合最少耦合路径，故 `chat_tasks.py` 无需改动。
- `DesignStreamViewer`(DesignStreamViewer.tsx) 当 `sessionId` 为空时用 `staticState`(:278)，可用于注入测试态，无需 mock hook。

---

## File Structure

后端(`backend/`，仓库分支 aliyun):
- Modify: `api/services/design/state_manager.py` — apply_operation 路由 + 新增 `_apply_page_content`
- Modify: `api/services/design/prompts.py` — `DESIGN_SYSTEM_PROMPT` 增加 HTML 页生成指引
- Test: `tests/design_html_page_test.py` — state_manager 的 page_content / type 保留 / html 页不扩高 + prompt 关键词

前端(`frontend/`，仓库分支 aliyun):
- Modify: `src/api/design.ts` — `DesignPage` 加 `type`/`html`；新增 `PageContentOperation` 并入联合类型
- Modify: `src/hooks/useDesignStream.ts` — `applyOperation` 加 `page_content` 分支
- Create: `src/components/DesignStreamViewer/HtmlPageRenderer.tsx` — iframe srcdoc 节流渲染
- Modify: `src/components/DesignStreamViewer/DesignStreamViewer.tsx` — 渲染分发 + 页签上色 + 工具栏按类型适配
- Modify: `src/components/DesignStreamViewer/DesignStreamViewer.css` — 页签类型色
- Test: `src/hooks/useDesignStream.test.tsx`、`src/components/DesignStreamViewer/HtmlPageRenderer.test.tsx`、`src/components/DesignStreamViewer/DesignStreamViewer.htmlpage.test.tsx`

---

## Task 1: 后端 state_manager 支持 page_content

**Files:**
- Modify: `api/services/design/state_manager.py` (apply_operation :141；新增方法)
- Test: `tests/design_html_page_test.py`

- [ ] **Step 1: 写失败测试**

Create `backend/tests/design_html_page_test.py`:

```python
"""HTML page (page-as-view) support in DesignStateManager.

Covers the new page_content append op, type preservation in text-stream
mode, and that html pages do not trigger svg auto-height expansion.
"""
from api.services.design.state_manager import DesignStateManager


class _FakeSession:
    """Minimal stand-in for DesignSession (apply_operation never hits DB)."""

    def __init__(self, state=None):
        self.current_state = state or {"pages": [], "elements": {}}
        self.version = 0

    def save(self, **kwargs):  # noqa: D401 - no-op for tests
        pass


def test_page_start_preserves_type():
    m = DesignStateManager(_FakeSession())
    m.apply_operation({
        "event": "page_start",
        "page": {"id": "h1", "name": "HTML", "type": "html",
                 "width": 1440, "height": 900},
    })
    assert m.get_page("h1")["type"] == "html"


def test_page_content_append_accumulates():
    m = DesignStateManager(_FakeSession({
        "pages": [{"id": "h1", "name": "HTML", "type": "html",
                   "width": 1440, "height": 900}],
        "elements": {},
    }))
    r1 = m.apply_operation({"event": "page_content", "pageId": "h1",
                            "op": "append", "html": "<div>"})
    r2 = m.apply_operation({"event": "page_content", "pageId": "h1",
                            "op": "append", "html": "hi</div>"})
    assert r1.success and r2.success
    assert m.get_page("h1")["html"] == "<div>hi</div>"


def test_page_content_missing_page_fails():
    m = DesignStateManager(_FakeSession())
    r = m.apply_operation({"event": "page_content", "pageId": "nope",
                           "op": "append", "html": "x"})
    assert not r.success


def test_html_page_end_does_not_expand_height():
    m = DesignStateManager(_FakeSession({
        "pages": [{"id": "h1", "type": "html", "width": 1440, "height": 900}],
        "elements": {},
    }))
    m.apply_operation({"event": "page_end", "pageId": "h1"})
    assert m.get_page("h1")["height"] == 900
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && pytest tests/design_html_page_test.py -v`
Expected: `test_page_content_append_accumulates` / `test_page_content_missing_page_fails` FAIL（apply_operation 对未知 event 返回 success=False；page_content 未实现）。`test_page_start_preserves_type` 与 `test_html_page_end_does_not_expand_height` 应已 PASS（验证既有行为）。

- [ ] **Step 3: 在 apply_operation 增加路由**

In `api/services/design/state_manager.py`, `apply_operation`(:141-155)，在 `elif event == "element":` 之后、`elif event == "done":` 之前插入：

```python
        elif event == "page_content":
            return self._apply_page_content(op)
```

- [ ] **Step 4: 新增 `_apply_page_content` 方法**

紧接 `_apply_page_end`(:198) 之后插入：

```python
    def _apply_page_content(self, op: dict[str, Any]) -> OperationResult:
        """Append streamed HTML content to an html-type page.

        Args:
            op: Operation with pageId, op="append" and html chunk.

        Returns:
            OperationResult: Result of the operation.
        """
        page_id = op.get("pageId") or self._current_page_id
        if not page_id:
            return OperationResult(
                success=False,
                error="pageId is required for page_content operation",
            )

        page = None
        for p in self.state.pages:
            if p.get("id") == page_id:
                page = p
                break
        if page is None:
            return OperationResult(
                success=False,
                error=f"Page with ID {page_id} not found",
            )

        if op.get("op", "append") == "append":
            page["html"] = (page.get("html") or "") + (op.get("html") or "")

        self.operation_history.append(op)
        return OperationResult(success=True)
```

- [ ] **Step 5: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && pytest tests/design_html_page_test.py -v`
Expected: 4 passed

- [ ] **Step 6: 提交**

```bash
cd /Users/prayer/yiju/backend
git add api/services/design/state_manager.py tests/design_html_page_test.py
git commit -m "feat(design): support html page_content op in state manager"
```

---

## Task 2: 后端 prompts 增加 HTML 页生成指引

**Files:**
- Modify: `api/services/design/prompts.py` (`DESIGN_SYSTEM_PROMPT` :157-246)
- Test: `tests/design_html_page_test.py` (追加)

- [ ] **Step 1: 追加失败测试**

在 `backend/tests/design_html_page_test.py` 末尾追加：

```python
def test_system_prompt_documents_html_page():
    from api.services.design.prompts import get_system_prompt

    p = get_system_prompt(use_tool_calling=False)
    assert "page_content" in p
    assert '"type":"html"' in p or '"type": "html"' in p
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/backend && pytest tests/design_html_page_test.py::test_system_prompt_documents_html_page -v`
Expected: FAIL（提示词尚未包含 HTML 页说明）

- [ ] **Step 3: 在 DESIGN_SYSTEM_PROMPT 增加 HTML 页章节**

In `api/services/design/prompts.py`，于 `DESIGN_SYSTEM_PROMPT` 的「## 支持的元素类型」段(:209-219) 之后、「## 设计规范」(:221) 之前，插入：

````text

## 【可选】HTML 页 — 真实可交互预览

除了上述用基础元素拼的 SVG 原型页，你**可以按需**额外产出 `type:"html"` 的页，直接生成真实可运行的 HTML（内联 CSS、可含少量原生 JS），用于需要高还原度或真实交互(按钮点击、tab 切换、表单)的场景。SVG 原型与 HTML 页**可并存**，由你按需求判断各产出几页、是否产出。

HTML 页的输出方式(仍是 JSON Lines，每行一个 JSON 对象)：

1. 先声明页面，标 `type:"html"`：
```
{"event":"page_start","page":{"id":"h1","name":"HTML预览","type":"html","width":1440,"height":900}}
```
2. 把整页 HTML **拆成多块**，逐块流式追加(每块一行 JSON，html 字段内的换行/双引号必须按 JSON 规则转义为 \\n 和 \\")，让预览边生成边长出来：
```
{"event":"page_content","pageId":"h1","op":"append","html":"<!doctype html><html><head><style>body{margin:0}</style></head><body>"}
{"event":"page_content","pageId":"h1","op":"append","html":"<header>...</header>"}
{"event":"page_content","pageId":"h1","op":"append","html":"</body></html>"}
```
3. 结束该页：
```
{"event":"page_end","pageId":"h1"}
```

HTML 页规则：
- 每个 page_content 的 html 是**一个 HTML 片段**，多块累积成完整文档；首块应含 `<!doctype html>` 起始，末块应闭合 `</body></html>`
- **每个 JSON 对象必须单独一行**，html 字段内禁止裸换行(用 \\n)
- HTML 页不要用 element op；SVG 原型页继续用 element op
````

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/backend && pytest tests/design_html_page_test.py -v`
Expected: 5 passed

- [ ] **Step 5: 提交**

```bash
cd /Users/prayer/yiju/backend
git add api/services/design/prompts.py tests/design_html_page_test.py
git commit -m "feat(design): guide LLM to emit html pages via page_content"
```

---

## Task 3: 前端 design.ts 类型扩展

**Files:**
- Modify: `frontend/src/api/design.ts` (`DesignPage` :8-13；`DesignOperation` :131-137)

- [ ] **Step 1: 扩展 DesignPage**

In `frontend/src/api/design.ts`，替换 `DesignPage`(:8-13)：

```ts
export interface DesignPage {
  id: string;
  name: string;
  width: number;
  height: number;
  /** Render type for page-as-view; defaults to 'svg' for backward compat */
  type?: 'svg' | 'html' | 'model';
  /** Accumulated HTML text when type === 'html' */
  html?: string;
}
```

- [ ] **Step 2: 新增 PageContentOperation 并入联合类型**

在 `DoneOperation`(:127-129) 之后插入：

```ts
export interface PageContentOperation {
  event: 'page_content';
  pageId: string;
  op: 'append';
  html: string;
}
```

并把它加进 `DesignOperation` 联合类型(:131-137)：

```ts
export type DesignOperation =
  | PageStartOperation
  | PageEndOperation
  | ElementAddOperation
  | ElementUpdateOperation
  | ElementDeleteOperation
  | PageContentOperation
  | DoneOperation;
```

- [ ] **Step 3: 类型检查通过**

Run: `cd /Users/prayer/yiju/frontend && npx tsc --noEmit 2>&1 | head -20`
Expected: 无新增报错（`applyOperation` 的 switch 因新增联合分支可能提示，将在 Task 4 处理；若 tsc 报 `page_content` 未处理，继续 Task 4）

- [ ] **Step 4: 提交**

```bash
cd /Users/prayer/yiju/frontend
git add src/api/design.ts
git commit -m "feat(design): add html page type and page_content op types"
```

---

## Task 4: 前端 applyOperation 处理 page_content

**Files:**
- Modify: `frontend/src/hooks/useDesignStream.ts` (`applyOperation` :77-133)
- Test: `frontend/src/hooks/useDesignStream.test.tsx`

- [ ] **Step 1: 写失败测试**

Create `frontend/src/hooks/useDesignStream.test.tsx`:

```tsx
import { describe, it, expect } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useLocalDesignState } from './useDesignStream';

describe('applyOperation page_content', () => {
  it('appends html chunks to the target page', () => {
    const { result } = renderHook(() =>
      useLocalDesignState({
        pages: [
          { id: 'h1', name: 'HTML', type: 'html', width: 1440, height: 900, html: '' },
        ],
        elements: {},
      }),
    );

    act(() => {
      result.current.applyOp({ event: 'page_content', pageId: 'h1', op: 'append', html: '<div>' });
    });
    act(() => {
      result.current.applyOp({ event: 'page_content', pageId: 'h1', op: 'append', html: 'x</div>' });
    });

    expect(result.current.state.pages[0].html).toBe('<div>x</div>');
  });
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/hooks/useDesignStream.test.tsx`
Expected: FAIL（`page_content` 未在 applyOperation 处理，html 仍为 ''）

- [ ] **Step 3: 在 applyOperation 增加 page_content 分支**

In `frontend/src/hooks/useDesignStream.ts`，`applyOperation`(:77) 的 switch 内、`case 'page_end':`(:127) 之前插入：

```ts
    case 'page_content': {
      const idx = newState.pages.findIndex((p) => p.id === operation.pageId);
      if (idx >= 0 && operation.op === 'append') {
        newState.pages[idx] = {
          ...newState.pages[idx],
          html: (newState.pages[idx].html || '') + operation.html,
        };
      }
      break;
    }

```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/hooks/useDesignStream.test.tsx`
Expected: 1 passed

- [ ] **Step 5: 提交**

```bash
cd /Users/prayer/yiju/frontend
git add src/hooks/useDesignStream.ts src/hooks/useDesignStream.test.tsx
git commit -m "feat(design): apply page_content op to accumulate page html"
```

---

## Task 5: 前端 HtmlPageRenderer 组件

**Files:**
- Create: `frontend/src/components/DesignStreamViewer/HtmlPageRenderer.tsx`
- Test: `frontend/src/components/DesignStreamViewer/HtmlPageRenderer.test.tsx`

- [ ] **Step 1: 写失败测试**

Create `frontend/src/components/DesignStreamViewer/HtmlPageRenderer.test.tsx`:

```tsx
import { describe, it, expect } from 'vitest';
import { render } from '@testing-library/react';
import { HtmlPageRenderer } from './HtmlPageRenderer';

describe('HtmlPageRenderer', () => {
  it('renders a sandboxed iframe whose srcdoc starts with the html', () => {
    const { container } = render(<HtmlPageRenderer html="<h1>Hi</h1>" />);
    const iframe = container.querySelector('iframe');
    expect(iframe).toBeTruthy();
    expect(iframe?.getAttribute('sandbox')).toContain('allow-scripts');
    expect(iframe?.getAttribute('srcdoc')).toContain('<h1>Hi</h1>');
  });
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/components/DesignStreamViewer/HtmlPageRenderer.test.tsx`
Expected: FAIL（模块不存在）

- [ ] **Step 3: 实现组件**

Create `frontend/src/components/DesignStreamViewer/HtmlPageRenderer.tsx`:

```tsx
/**
 * HtmlPageRenderer - renders a streamed HTML page inside a sandboxed iframe.
 *
 * During streaming the `html` prop changes rapidly; srcdoc updates are
 * throttled so the iframe is not reloaded on every chunk (avoids flicker).
 */
import { useEffect, useRef, useState } from 'react';

export interface HtmlPageRendererProps {
  /** Accumulated HTML document text */
  html: string;
  /** Throttle interval (ms) for srcdoc updates during streaming */
  throttleMs?: number;
}

export function HtmlPageRenderer({ html, throttleMs = 150 }: HtmlPageRendererProps) {
  const [srcDoc, setSrcDoc] = useState(html);
  const pendingRef = useRef(html);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    pendingRef.current = html;
    if (timerRef.current) return; // a flush is already scheduled
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      setSrcDoc(pendingRef.current);
    }, throttleMs);
  }, [html, throttleMs]);

  useEffect(
    () => () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    },
    [],
  );

  return (
    <iframe
      className="design-viewer__html-frame"
      title="HTML preview"
      sandbox="allow-scripts"
      srcDoc={srcDoc}
      style={{ width: '100%', height: '100%', border: 'none', background: '#fff' }}
    />
  );
}

export default HtmlPageRenderer;
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/components/DesignStreamViewer/HtmlPageRenderer.test.tsx`
Expected: 1 passed

- [ ] **Step 5: 提交**

```bash
cd /Users/prayer/yiju/frontend
git add src/components/DesignStreamViewer/HtmlPageRenderer.tsx src/components/DesignStreamViewer/HtmlPageRenderer.test.tsx
git commit -m "feat(design): add HtmlPageRenderer with throttled srcdoc"
```

---

## Task 6: DesignStreamViewer 渲染分发 + 页签上色 + 工具栏适配

**Files:**
- Modify: `frontend/src/components/DesignStreamViewer/DesignStreamViewer.tsx`
- Test: `frontend/src/components/DesignStreamViewer/DesignStreamViewer.htmlpage.test.tsx`

- [ ] **Step 1: 写失败测试**

Create `frontend/src/components/DesignStreamViewer/DesignStreamViewer.htmlpage.test.tsx`:

```tsx
import { describe, it, expect } from 'vitest';
import { render } from '@testing-library/react';
import { DesignStreamViewer } from './DesignStreamViewer';

describe('DesignStreamViewer multi-type pages', () => {
  it('renders an iframe for an html page via staticState', () => {
    const { container } = render(
      <DesignStreamViewer
        staticState={{
          pages: [{ id: 'h1', name: 'HTML', type: 'html', width: 1440, height: 900, html: '<h1>Hi</h1>' }],
          elements: {},
        }}
      />,
    );
    expect(container.querySelector('iframe')).toBeTruthy();
    // svg canvas should not be the visible renderer for an html page
    expect(container.querySelector('.design-viewer__canvas')).toBeNull();
  });

  it('colors page tabs by page type', () => {
    const { container } = render(
      <DesignStreamViewer
        staticState={{
          pages: [
            { id: 'p1', name: 'A', type: 'svg', width: 1440, height: 900 },
            { id: 'h1', name: 'B', type: 'html', width: 1440, height: 900, html: '' },
          ],
          elements: {},
        }}
      />,
    );
    expect(container.querySelector('.design-viewer__page-tab--svg')).toBeTruthy();
    expect(container.querySelector('.design-viewer__page-tab--html')).toBeTruthy();
  });
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/components/DesignStreamViewer/DesignStreamViewer.htmlpage.test.tsx`
Expected: FAIL（html 页仍渲染 svg canvas、无 iframe；页签无 type class）

- [ ] **Step 3: 导入 HtmlPageRenderer**

In `frontend/src/components/DesignStreamViewer/DesignStreamViewer.tsx`，于 `import DesignElementRenderer from './DesignElement';`(:22) 之后插入：

```tsx
import { HtmlPageRenderer } from './HtmlPageRenderer';
```

- [ ] **Step 4: 渲染分发——按 currentPage.type 选渲染器**

把 canvas-wrapper 区块(:468-498) 整体替换为：

```tsx
      <div className="design-viewer__canvas-wrapper">
        {currentPage.type === 'html' ? (
          <HtmlPageRenderer html={currentPage.html || ''} />
        ) : (
          <svg
            className="design-viewer__canvas"
            width={currentPage.width * zoom}
            height={currentPage.height * zoom}
            viewBox={`0 0 ${currentPage.width} ${currentPage.height}`}
          >
            <rect
              x="0"
              y="0"
              width={currentPage.width}
              height={currentPage.height}
              fill="#FFFFFF"
              className="design-viewer__background"
            />

            <AnimatePresence>
              {pageElements.map((element, index) => (
                <DesignElementRenderer
                  key={element.id}
                  element={element}
                  index={index}
                  isStreaming={isStreaming}
                  allElements={state.elements}
                  isSelected={selectedElementIds?.has(element.id) ?? false}
                  onElementClick={onElementClick ? (_el) => onElementClick(_el) : undefined}
                />
              ))}
            </AnimatePresence>
          </svg>
        )}
      </div>
```

- [ ] **Step 5: 缩放控件仅对非 html 页显示**

把缩放控件条件(:401) 由 `{showControls && (` 改为：

```tsx
      {showControls && currentPage.type !== 'html' && (
```

- [ ] **Step 6: stats 仅对非 html 页显示**

把底部 stats(:541-545) 整体替换为：

```tsx
      {currentPage.type !== 'html' && (
        <div className="design-viewer__stats">
          <span>
            {pageElements.length} elements | {currentPage.width}x{currentPage.height}
          </span>
        </div>
      )}
```

- [ ] **Step 7: 页签按类型加 class**

把页签按钮(:524-537) 的 `className` 改为(其余不变)：

```tsx
              className={`design-viewer__page-tab design-viewer__page-tab--${
                page.type || 'svg'
              } ${index === currentPageIndex ? 'design-viewer__page-tab--active' : ''}`}
```

- [ ] **Step 8: 跑测试确认通过**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/components/DesignStreamViewer/DesignStreamViewer.htmlpage.test.tsx`
Expected: 2 passed

- [ ] **Step 9: 提交**

```bash
cd /Users/prayer/yiju/frontend
git add src/components/DesignStreamViewer/DesignStreamViewer.tsx src/components/DesignStreamViewer/DesignStreamViewer.htmlpage.test.tsx
git commit -m "feat(design): dispatch renderer by page type and color page tabs"
```

---

## Task 7: 页签类型色 CSS

**Files:**
- Modify: `frontend/src/components/DesignStreamViewer/DesignStreamViewer.css`

- [ ] **Step 1: 追加类型色样式**

在 `frontend/src/components/DesignStreamViewer/DesignStreamViewer.css` 末尾追加：

```css
/* page-as-view: color page tabs by render type */
.design-viewer__page-tab--svg {
  border-bottom: 2px solid #1677ff;
}
.design-viewer__page-tab--html {
  border-bottom: 2px solid #22a06b;
}
.design-viewer__page-tab--model {
  border-bottom: 2px solid #8b5cf6;
}
.design-viewer__page-tab--active.design-viewer__page-tab--svg {
  background: rgba(22, 119, 255, 0.12);
}
.design-viewer__page-tab--active.design-viewer__page-tab--html {
  background: rgba(34, 160, 107, 0.12);
}
.design-viewer__page-tab--active.design-viewer__page-tab--model {
  background: rgba(139, 92, 246, 0.12);
}
.design-viewer__html-frame {
  display: block;
}
```

- [ ] **Step 2: 构建校验**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/components/DesignStreamViewer && npx tsc --noEmit 2>&1 | head -20`
Expected: DesignStreamViewer 相关测试全 pass；tsc 无新增报错

- [ ] **Step 3: 提交**

```bash
cd /Users/prayer/yiju/frontend
git add src/components/DesignStreamViewer/DesignStreamViewer.css
git commit -m "style(design): color page tabs by render type"
```

---

## Task 8: 全量回归

- [ ] **Step 1: 后端回归**

Run: `cd /Users/prayer/yiju/backend && pytest tests/design_html_page_test.py -v`
Expected: 5 passed

- [ ] **Step 2: 前端回归(含既有 tabs 测试不被破坏)**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/components/DesignStreamViewer src/hooks src/pages/HomeV2/modules/tabs`
Expected: 全部 pass

- [ ] **Step 3: 类型与 lint**

Run: `cd /Users/prayer/yiju/frontend && npx tsc --noEmit && npm run lint 2>&1 | tail -20`
Expected: 无新增错误

---

## 丢块问题 — 已根治 (2026-06-21, commit 4c18e49a)

原始方案让 LLM 把整段 HTML 转义进单行 JSON、后端按行 `json.loads` 严格解析，失败静默跳过 → 丢块。调研 9 个开源 artifact 实现 (llamacoder / bolt.diy / OpenUI / Open WebUI / LibreChat / screenshot-to-code / e2b-fragments / assistant-ui / Vercel AI SDK) 后确认:没有任何项目让模型自转义 HTML 进 JSON;主流是**原文/fenced 文本流 + 容错解析**，少数走结构化 JSON/tool-call 但**必配 `parsePartialJson` 容错层**(绝非 `json.loads` 严格解析)。

**根治实现 (已落地)**:HTML 不再经 JSON 转义,改为 ` ```html <pageId> ` fenced 原文流。`_stream_design_ops_text` 升级为双模式 lexer:JSON 行模式(SVG op 不变) + ```html 原文累积模式(逐行 emit `page_content` append,原文不转义)。HTML 充斥的引号/换行不再破坏解析 → 零丢块。prompt(Task 2)同步改为 fenced 格式。前端契约不变(仍收 `page_content` op)。测试见 `tests/design_html_page_test.py`(8 passed,含 fenced 块、跨 chunk 切断、SVG 不受影响)。

**为何不用 tool-call**:Anthropic `eager_input_streaming` 能让 tool-call 流式,但我们 provider(DashScope/qwen/SiliconFlow,tools.py:825)不支持增量 tool streaming → tool-call 会退化为"生成完才渲染"。fenced 文本流 provider-agnostic,是我们场景的最优解。

## 不做(YAGNI)

- 3D/model 不实现，仅保留 `type:'model'` 枚举位与页签色；渲染分发对非 html 一律走 svg 分支。
- 不改 tools.py（消费循环已通用）、不新增 SSE 事件类型、不拆多 session、不动 Centrifugo 频道、不做 feature flag。
