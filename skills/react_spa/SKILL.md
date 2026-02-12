---
name: react_spa
description: "React 单页应用开发最佳实践"
tags: [react, spa, frontend, typescript]
---

# React SPA 开发指引

## 项目结构

```
src/
  components/       # 可复用 UI 组件
    ui/             # 基础 UI 原子组件（Button, Input, Card...）
    layout/         # 布局组件（Header, Sidebar, Footer...）
  pages/            # 页面级组件，对应路由
  hooks/            # 自定义 React Hooks
  services/         # API 调用层
  stores/           # 状态管理（Zustand / Context）
  types/            # TypeScript 类型定义
  utils/            # 工具函数
  assets/           # 静态资源（图片、字体等）
```

## 编码规范

### 组件编写
- 使用函数式组件 + TypeScript
- Props 使用 `interface` 定义，命名为 `{ComponentName}Props`
- 使用 `export default function ComponentName()` 导出
- 每个组件一个文件，文件名与组件名一致（PascalCase）

### 状态管理
- 局部状态用 `useState` / `useReducer`
- 跨组件共享用 Zustand store 或 React Context
- 避免 prop drilling 超过 2 层

### 路由
- 使用 React Router v6+ 的 `createBrowserRouter`
- 页面级组件放在 `pages/` 目录
- 使用 lazy loading：`React.lazy(() => import('./pages/Home'))`

### API 调用
- 统一放在 `services/` 目录
- 使用 axios 或 fetch 封装基础请求
- 请求/响应类型要明确定义

## 性能优化
- 使用 `React.memo` 包裹纯展示组件
- 使用 `useMemo` / `useCallback` 避免不必要的重渲染
- 图片使用懒加载
- 路由级别代码分割

## 常见模式

### 表单处理
```tsx
import { useState, FormEvent } from 'react';

interface FormData {
  name: string;
  email: string;
}

export default function ContactForm() {
  const [form, setForm] = useState<FormData>({ name: '', email: '' });

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    // submit logic
  };

  return (
    <form onSubmit={handleSubmit}>
      <input
        value={form.name}
        onChange={e => setForm(prev => ({ ...prev, name: e.target.value }))}
      />
      {/* ... */}
    </form>
  );
}
```

### 数据获取
```tsx
import { useEffect, useState } from 'react';

export function useApi<T>(url: string) {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);

  useEffect(() => {
    fetch(url)
      .then(res => res.json())
      .then(setData)
      .catch(setError)
      .finally(() => setLoading(false));
  }, [url]);

  return { data, loading, error };
}
```
