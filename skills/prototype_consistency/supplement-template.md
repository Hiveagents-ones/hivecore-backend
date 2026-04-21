# Prototype Supplement: {page_name}

## Source Req
{req_id}: {req_content}

## Layout
- 结构: [grid / flex / sidebar / full-width]
- 响应式: [mobile-first / desktop-only / fluid]
- 间距规范: [tailwind tokens，如 p-4 m-6 gap-8]

## Components
- [Button]: 主色 primary / 次色 secondary / 位置
- [Input]: type=[text/email/password/...] / 占位符
- [Card/Table/Modal/List]: 数据源 / 排序 / 分页

## Colors / Typography
- 遵循 design-tokens.css / tailwind.config.ts
- 主色: [hex or token]
- 字体: [font-family + size + weight]

## Interactions
- Click [button.primary] → [navigate/submit/open-modal]
- Submit form → [API endpoint + expected payload + success UI]
- Error states: [display inline / toast / error-page]

## Acceptance Criteria
- [ ] 页面可打开无 console error
- [ ] 响应式 breakpoints 正常（sm/md/lg）
- [ ] 主交互触发正确流程
- [ ] 错误状态有视觉反馈
