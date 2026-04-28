# HiveCore 错误码表

> 共 80 条，10 个模块 | 编码规则：`T(1位) + MM(2位模块码) + NNNN(4位序号)` = 7 位纯数字
>
> T: `4`=客户端问题 `5`=服务端问题 `2`=业务状态（非错误）
>
> API: `GET /api/v1/error-codes/`

---

### AUTH（01 — 认证与登录）17 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4010001` | error | 401 | INFO | 登录已过期，请重新登录 | Session expired, please log in again | 否 | 否 | redirect→/login | — |
| `4010002` | error | 401 | ERROR | 登录信息异常，请重新登录 | Invalid session, please log in again | 否 | 是 | redirect→/login | — |
| `4010003` | error | 401 | INFO | 登录已过期，请重新登录 | Session expired, please log in again | 否 | 否 | redirect→/login | — |
| `4010004` | error | 401 | INFO | 您的账号已在其他设备登录 | Your account is logged in on another device | 否 | 否 | modal | — |
| `4010005` | error | 400 | WARN | 账号或密码错误 | Incorrect account or password | 是 | 否 | toast | — |
| `4010006` | error | 400 | DEBUG | 图形验证码错误 | Incorrect captcha | 是 | 否 | toast | — |
| `4010007` | error | 400 | DEBUG | 图形验证码已过期 | Captcha expired | 是 | 否 | toast | — |
| `4010008` | error | 400 | DEBUG | 验证码错误 | Incorrect verification code | 是 | 否 | toast | — |
| `4010009` | error | 400 | DEBUG | 验证码已过期 | Verification code expired | 是 | 否 | toast | — |
| `4010010` | error | 403 | ERROR | 密码错误次数过多，账号已锁定 15 分钟 | Too many failed attempts, account locked for 15 minutes | 否 | 是 | modal | — |
| `4010011` | error | 403 | ERROR | 账号已被禁用 | Account has been disabled | 否 | 否 | modal | — |
| `4010012` | error | 403 | WARN | 账号未激活 | Account not activated | 否 | 否 | redirect→/activate | — |
| `4010013` | error | 403 | WARN | 当前 IP 访问受限 | Access restricted from your IP | 否 | 是 | modal | — |
| `4010014` | error | 429 | WARN | 短信发送过于频繁，请稍后再试 | SMS rate limit reached, please wait | 是 | 否 | retry(60s) | — |
| `4010015` | error | 429 | WARN | 今日短信发送次数已达上限 | Daily SMS limit reached | 否 | 否 | modal | — |
| `4010016` | error | 400 | DEBUG | 密码不符合要求，至少需要6个字符 | Password does not meet requirements, minimum 6 characters | 是 | 否 | toast | — |
| `4010017` | error | 400 | WARN | 原密码错误 | Current password is incorrect | 是 | 否 | toast | — |

### REG（02 — 注册与激活）8 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4020001` | error | 409 | DEBUG | 该手机号/邮箱已注册 | This phone number/email is already registered | 否 | 否 | toast | — |
| `4020002` | error | 400 | DEBUG | 密码强度不足 | Password too weak | 是 | 否 | toast | — |
| `4020003` | error | 400 | DEBUG | 注册验证码错误 | Incorrect verification code | 是 | 否 | toast | — |
| `4020004` | error | 400 | DEBUG | 注册验证码已过期 | Verification code expired | 是 | 否 | toast | — |
| `4020005` | error | 400 | INFO | 激活链接已过期 | Activation link expired | 是 | 否 | toast | — |
| `4020006` | error | 400 | WARN | 激活链接无效 | Invalid activation link | 否 | 否 | modal | — |
| `4020007` | error | 400 | WARN | 邀请码无效，请输入正确的邀请码 | Invalid invitation code, please enter a valid one | 否 | 否 | toast | — |
| `4020008` | error | 400 | WARN | 邀请码已失效或已达到使用上限 | Invitation code is invalid or has reached its usage limit | 否 | 否 | modal | — |

### PERM（03 — 权限与访问控制）3 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4030001` | error | 403 | WARN | 无权限访问该项目 | No permission to view this project | 否 | 否 | redirect→/projects | — |
| `4030002` | error | 403 | WARN | 无权限使用该 Agent | No permission to use this Agent | 否 | 否 | redirect→/agents | — |
| `4030003` | error | 403 | WARN | 无权限执行该操作 | No permission to perform this action | 否 | 否 | toast | — |

### FILE（04 — 文件与存储）8 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4040001` | error | 400 | INFO | 单文件不能超过{limit}，当前套餐：{tier} | File exceeds the {limit} limit for {tier} plan | 否 | 否 | modal | tier, limit |
| `4040002` | error | 400 | WARN | 不支持该文件类型 | Unsupported file type | 否 | 否 | toast | — |
| `4040003` | error | 422 | WARN | 存储空间已满，已用 {used}/{total} | Storage full, {used}/{total} used | 否 | 否 | modal | used, total |
| `4040004` | error | 400 | DEBUG | 文件名包含非法字符 | Filename contains invalid characters | 是 | 否 | toast | — |
| `4040005` | error | 409 | DEBUG | 文件 {filename} 已存在 | File {filename} already exists | 是 | 否 | modal | filename |
| `5040001` | error | 502 | ERROR | 文件上传失败 | File upload failed | 是 | 是 | retry | — |
| `5040002` | error | 502 | DEBUG | 上传过程中网络中断 | Network error during upload | 是 | 否 | retry | — |
| `5040003` | error | 502 | ERROR | 文件服务异常，请重试 | File service error, please retry | 是 | 是 | retry | — |

### PROJ（05 — 项目管理）5 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4050001` | error | 422 | WARN | 项目数量已达上限（{current}/{max}），当前套餐：{tier} | Project limit reached ({current}/{max}) for {tier} plan | 否 | 否 | modal | tier, current, max |
| `4050002` | error | 422 | WARN | 并行项目数已达上限（{current}/{max}），当前套餐：{tier} | Concurrent project limit reached ({current}/{max}) for {tier} plan | 否 | 否 | modal | tier, current, max |
| `4050003` | error | 422 | WARN | 积分不足，当前余额：{balance} | Insufficient credits, current balance: {balance} | 否 | 否 | modal | balance |
| `4050004` | error | 409 | DEBUG | 项目名称 {name} 已存在 | Project name {name} already exists | 是 | 否 | toast | name |
| `4050005` | error | 400 | DEBUG | 项目描述过长，最多 {max_length} 个字符 | Description too long, maximum {max_length} characters | 是 | 否 | toast | max_length |

### TEAM（06 — 团队与 Agent）4 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4060001` | warning | 422 | INFO | 未找到匹配的 Agent | No matching Agent found | 否 | 否 | toast | — |
| `4060002` | error | 409 | DEBUG | Agent 名称已存在 | Agent name already exists | 是 | 否 | toast | — |
| `4060003` | error | 422 | WARN | Agent 数量已达上限 | Agent limit reached | 否 | 否 | modal | — |
| `5060001` | error | 500 | ERROR | 团队组建超时 | Team assembly timed out | 是 | 是 | retry | — |

### EXEC（07 — 任务执行）14 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `2070001` | status | — | INFO | 任务已取消 | Task cancelled | 否 | 否 | none | — |
| `2070002` | status | — | INFO | 任务排队中 | Task queued | 否 | 否 | none | — |
| `4070001` | error | 404 | WARN | 依赖资源缺失 | Required resource not found | 否 | 否 | toast | — |
| `4070002` | warning | 422 | INFO | 任务等待用户补充信息 | Task is waiting for user input | 否 | 否 | modal | — |
| `4070003` | error | 400 | INFO | 当前状态（{current_status}）不允许此操作 | Operation not allowed in current state ({current_status}) | 否 | 否 | toast | current_status |
| `4070004` | error | 404 | WARN | 产物不存在或不可用 | Artifact not found or unavailable | 否 | 否 | toast | — |
| `4070005` | error | 413 | INFO | 产物过大，无法直接下载 | Artifact too large for direct download | 否 | 否 | toast | — |
| `5070001` | error | 503 | ERROR | 任务执行超时 | Task timed out | 是 | 是 | retry | — |
| `5070002` | error | 500 | ERROR | 任务执行失败 | Task execution failed | 是 | 是 | retry | — |
| `5070003` | error | 502 | ERROR | AI 服务暂时不可用 | AI service unavailable | 是 | 是 | retry | — |
| `5070004` | error | 429 | WARN | AI 服务繁忙，请稍后再试 | AI service busy, please wait | 是 | 是 | retry(60s) | — |
| `5070005` | error | 503 | ERROR | 计算资源不足 | Compute resources unavailable | 是 | 是 | retry | — |
| `5070006` | error | 502 | ERROR | 工具服务连接异常 | Tool service connection failed | 是 | 是 | retry | — |
| `5070007` | error | 503 | FATAL | 任务队列服务不可用 | Task queue service unavailable | 否 | 是 | none | — |

### DLVR（08 — 交付与下载）3 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `2080001` | status | 202 | INFO | 文件打包中，请稍候 | Packaging files, please wait | 是 | 否 | retry(10s) | — |
| `4080001` | error | 404 | WARN | 交付文件已删除或已过期 | Delivery file not found or expired | 否 | 否 | toast | — |
| `4080002` | error | 403 | INFO | 下载链接已过期 | Download link expired | 是 | 否 | retry | — |

### PAY（09 — 支付与计费）8 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4090001` | error | 400 | ERROR | 支付金额异常 | Payment amount error | 否 | 是 | modal | — |
| `4090002` | error | 409 | WARN | 该订单已支付，请勿重复支付 | This order has already been paid | 否 | 否 | modal | — |
| `4090003` | error | 500 | ERROR | 退款失败 | Refund failed | 是 | 是 | toast | — |
| `4090004` | error | 400 | WARN | 优惠券/积分抵扣异常 | Coupon or credits deduction error | 是 | 否 | toast | — |
| `4090005` | error | 400 | INFO | 该支付方式暂不可用 | Payment method not available | 否 | 否 | toast | — |
| `4090006` | error | 404 | INFO | 订单不存在 | Order not found | 否 | 否 | toast | — |
| `5090001` | error | 502 | ERROR | 支付渠道异常 | Payment channel error | 是 | 是 | retry | — |
| `5090002` | error | 502 | WARN | 支付超时 | Payment timed out | 是 | 否 | retry | — |

### SYS（99 — 系统级）10 条

| 错误码 | 类型 | HTTP | 等级 | 场景(中) | 场景(英) | 可重试 | 告警 | action | params |
|--------|------|------|------|----------|----------|--------|------|--------|--------|
| `4990001` | error | 429 | WARN | 请求过于频繁，请稍后再试 | Too many requests, please slow down | 是 | 否 | retry(60s) | — |
| `4990002` | error | 413 | INFO | 请求体过大 | Request too large | 否 | 否 | toast | — |
| `4990003` | error | 404 | INFO | 资源不存在 | Resource not found | 否 | 否 | toast | — |
| `4990004` | error | 400 | DEBUG | 缺少必填参数：{field} | Missing required parameter: {field} | 是 | 否 | toast | field |
| `4990005` | error | 400 | DEBUG | 参数格式错误：{detail} | Invalid parameter format: {detail} | 是 | 否 | toast | detail |
| `4990006` | error | 400 | WARN | 租户上下文无效 | Invalid tenant context | 否 | 否 | toast | — |
| `5990001` | error | 503 | WARN | 服务维护中，请稍后访问 | Service under maintenance | 是 | 否 | modal | — |
| `5990002` | error | 500 | FATAL | 数据库连接异常 | Database connection error | 否 | 是 | none | — |
| `5990003` | error | 500 | FATAL | Redis 连接异常 | Redis connection error | 否 | 是 | none | — |
| `5990004` | error | 502 | WARN | 短信服务故障 | SMS service error | 是 | 是 | none | — |
