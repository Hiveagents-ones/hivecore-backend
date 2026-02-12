---
name: tailwind_css
description: "Tailwind CSS 样式开发规范"
tags: [tailwind, css, styling, frontend]
---

# Tailwind CSS 开发指引

## 基础原则

- 优先使用 Tailwind utility classes，避免写自定义 CSS
- 使用 `@apply` 仅在需要复用的组件样式中
- 响应式设计使用 mobile-first：`sm:` → `md:` → `lg:` → `xl:`

## 常用模式

### 布局
```html
<!-- 居中容器 -->
<div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">

<!-- Flexbox 居中 -->
<div class="flex items-center justify-center min-h-screen">

<!-- Grid 布局 -->
<div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
```

### 卡片组件
```html
<div class="rounded-lg border border-gray-200 bg-white p-6 shadow-sm hover:shadow-md transition-shadow">
  <h3 class="text-lg font-semibold text-gray-900">标题</h3>
  <p class="mt-2 text-sm text-gray-600">描述文字</p>
</div>
```

### 按钮样式
```html
<!-- 主按钮 -->
<button class="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2">

<!-- 次按钮 -->
<button class="rounded-md border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50">
```

## 响应式设计

| 断点 | 最小宽度 | 典型设备 |
|------|---------|---------|
| `sm` | 640px | 大手机 |
| `md` | 768px | 平板 |
| `lg` | 1024px | 笔记本 |
| `xl` | 1280px | 桌面 |
| `2xl` | 1536px | 大屏 |

## 暗色模式

```html
<div class="bg-white dark:bg-gray-900 text-gray-900 dark:text-gray-100">
```

## 自定义配置

在 `tailwind.config.js` 中扩展主题：
```js
module.exports = {
  theme: {
    extend: {
      colors: {
        brand: {
          50: '#eff6ff',
          500: '#3b82f6',
          900: '#1e3a8a',
        },
      },
    },
  },
};
```

## 注意事项
- 不要使用 `@tailwind` 以外的方式引入样式（除非有特殊需求）
- class 顺序建议：布局 → 尺寸 → 间距 → 字体 → 颜色 → 边框 → 效果
- 避免在 JSX 中使用过长的 className，提取为变量或使用 `clsx`/`cn` 工具
