# OSS CORS 修复 + 余额守卫真值化 + Overdraft 回填 Design

**Date**: 2026-05-12
**Scope**: Backend (`tenants/`, `execution/`, `scripts/`) + 一次性数据修复
**Goal**: 修复用户 17882212132 反馈的工单上传失败 + 项目无法启动；同时治理同类历史漂移

## 背景

用户 17882212132 反馈"无法上传工单 / 无法创建项目"。排查实证：

1. **工单 OSS 直传 403**：`pro-hive` bucket 的 CORS allowlist 缺 `https://ones.yisuitec.com`，浏览器 preflight 直接被 OSS 拒。`test-hives` bucket 同样缺 `https://onestest.yisuitec.com`。`pro-hive-admin` 整体不放任何 CORS（admin 前端只用 `<a href>` 下载，业务上不需要）
2. **守卫忽略透支额度（潜在 bug）**：`tenants/guards.py:check_credits_balance` 只判定 `credits_balance > 0`，**完全没用 `tenant.overdraft_limit`**；而模型层 `Tenant.has_balance` 已正确实现 `(wallet_balance + overdraft_limit) > 0`。两者不一致
3. **错误码 params 假数据**：`execution/views.py:509` 抛 `BusinessError(4050003, params={"balance": "0"})` 写死 0；`:514` 抛 `BusinessError(4050002, params={"tier": "current", "current": "N/A", "max": "N/A"})` 同样写死。前端弹窗永远显示 0 / N/A，用户拿不到真实余额
4. **Overdraft 历史漂移**：121 个 tenant 中 113 个（93%）overdraft_limit=0。原因是 `WALLET_DEFAULT_OVERDRAFT=3.5` + `WALLET_TIER_CONFIG` 仅在 `initialize_wallet_for_tenant`（注册时）调用，老 tenant 注册时这个机制还没上线；`add_balance` / `grant_subscription_credits` 都不会回填。产品意图"每个用户都有透支额度"在这批人身上不成立

## 设计目标

- 用户 17882212132 重新提交工单可成功上传（OSS 直传不再 403）
- 4050002/4050003 BusinessError.params 携带真实数字，前端弹窗显示正确余额/并发数
- 守卫与 `Tenant.has_balance` 语义对齐，正确利用 overdraft 额度
- 113 个老 tenant 按 tier 拿到对应 overdraft；以后任何 wallet 收入路径都自动 reconcile，杜绝再漂移

非目标：
- 不重构错误码体系
- 不动 admin / pro-hive-admin 业务逻辑
- 不引入新的 overdraft 默认值，沿用 `WALLET_TIER_CONFIG`

## 改动一：OSS Bucket CORS

### 目标矩阵

每个 bucket 仅放行业务上确实跨域调用其的前端 Origin（最小权限）：

| Bucket | 允许的 Origin |
|---|---|
| `pro-hive` | `https://bit.yisuitec.com`、`https://ones.yisuitec.com`、`http://localhost:5173` |
| `test-hives` | `https://bittest.yisuitec.com`、`https://onestest.yisuitec.com`、`http://localhost:5173` |
| `pro-hive-admin` | （维持现状，无业务侧跨域需求） |

method/header/age 沿用 `bit.yisuitec.com` 现有规则：
- `AllowedMethods`: `GET, PUT, POST, HEAD`
- `AllowedHeaders`: `content-type`
- `ExposeHeaders`: `ETag, x-oss-request-id`
- `MaxAgeSeconds`: `3600`
- `AllowCredentials`: `true`

### 实现

新建 `scripts/oss_cors_reconcile.py`：

```python
# 顶部声明 source-of-truth 表
TARGET = {
    "pro-hive": [
        "https://bit.yisuitec.com",
        "https://ones.yisuitec.com",
        "http://localhost:5173",
    ],
    "test-hives": [
        "https://bittest.yisuitec.com",
        "https://onestest.yisuitec.com",
        "http://localhost:5173",
    ],
}

# CORS rule 模板沿用 bit 现有配置
RULE_TEMPLATE = {
    "allowed_methods": ["GET", "PUT", "POST", "HEAD"],
    "allowed_headers": ["content-type"],
    "expose_headers": ["ETag", "x-oss-request-id"],
    "max_age_seconds": 3600,
    "allow_credentials": True,
}
```

行为：
1. `--dry-run`（默认）：读现状、对比目标、打印 diff、不写
2. `--apply`：写入前先 dump 旧规则到 `oss-cors-backup-<bucket>-<ts>.json`；再调用 `oss2.Bucket.put_bucket_cors(BucketCors(rules))` 覆盖
3. 跑后用 `requests.options(..., headers={Origin, AC-Request-Method, AC-Request-Headers})` preflight 验证每个 Origin 返回 200
4. 凭据复用 backend 现有 OSS 配置（`backend/cloud_storage` 已封装）

下次再加子站：改 `TARGET` 表 + 重跑脚本即可。

## 改动二：余额守卫真值化

### `tenants/guards.py:check_credits_balance`

```python
def check_credits_balance(tenant) -> tuple[bool, str]:
    if tenant.has_balance:
        return True, (
            f"Credits: {tenant.credits_balance}, "
            f"available: ¥{tenant.get_available_balance():.2f}"
        )
    return False, (
        "Insufficient balance to start a new task. "
        "Please recharge your account."
    )
```

判定语义改为 `wallet_balance + overdraft_limit > 0`（与 `Tenant.has_balance` 一致）。

### `execution/views.py`

```python
# line 509
can, msg = check_credits_balance(tenant)
if not can:
    raise BusinessError(
        4050003,
        params={"balance": str(tenant.credits_balance)},
    )

# line 514
can, msg = check_concurrent_tasks(tenant)
if not can:
    from execution.models import ExecutionRound
    current_running = ExecutionRound.objects.filter(
        tenant=tenant, status__in=("pending", "running"),
    ).count()
    from tenants.tier_config import get_effective_limits
    max_concurrent = get_effective_limits(tenant).max_concurrent_tasks
    raise BusinessError(
        4050002,
        params={
            "tier": tenant.effective_tier,
            "current": str(current_running),
            "max": str(max_concurrent),
        },
    )
```

注意：4050003 显示给用户的 `balance` 字段沿用 `credits_balance`（用户语言是"积分"，工单原文"积分显示为-21剩余"印证）；判定阈值用 available_balance（带 overdraft），但不在错误文案里展示给用户，避免增加理解负担。

## 改动三：Overdraft 回填 + reconcile 不变式

### 一次性回填

新建 `tenants/management/commands/reconcile_overdraft.py`：

```python
class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--backup-path", default="overdraft_backup_<ts>.json")

    def handle(self, *args, **opts):
        from tenants.models import Tenant
        from tenants.tier_config import get_tier_overdraft  # 见下
        # 1. dump 改前快照
        # 2. 遍历 Tenant.objects.all()
        #    target = get_tier_overdraft(tenant.effective_tier)
        #    if tenant.overdraft_limit < target: 拉到 target
        #    if tenant.overdraft_limit >= target: 不动 (避免踩到 99999 那个手动调过的)
        # 3. dry-run / apply 两种模式
```

`get_tier_overdraft(tier)` 从 `settings.WALLET_TIER_CONFIG[tier].overdraft_limit` 读取。

### 持续不变式

新建 `tenants.wallet.reconcile_overdraft(tenant)` 工具函数：

```python
def reconcile_overdraft(tenant) -> bool:
    """Pull overdraft_limit up to tier default if it is currently lower.

    Idempotent: only raises, never lowers (preserves manually-set high values
    like the 99999 admin override).

    Returns True if value changed, False otherwise.
    """
    from django.conf import settings
    target = settings.WALLET_TIER_CONFIG.get(
        tenant.effective_tier, {}
    ).get("overdraft_limit", Decimal("0"))
    if tenant.overdraft_limit >= target:
        return False
    tenant.overdraft_limit = target
    tenant.save(update_fields=["overdraft_limit", "updated_at"])
    return True
```

调用点：
- `tenants.wallet.add_balance` 末尾
- `tenants.wallet.grant_subscription_credits` 末尾
- `tenants.wallet.grant_supporter_credits` 末尾
- 任何会改 `tenant.effective_tier` 的路径（订阅升级、手动 tier 调整）

幂等性保证：仅当当前值 < 目标值时拉高；不会覆盖手动调过的高值。

## 测试

| 测试文件 | 覆盖 |
|---|---|
| `tests/oss_cors_reconcile_test.py` | mock `oss2` client，断言生成的 rule 与 TARGET 表一致；--dry-run 不写库；--apply 先 dump backup |
| `tests/guards_overdraft_test.py` | 边界：(credits=-50, wallet=-5, overdraft=10) → True；(credits=0, wallet=-3.5, overdraft=3.5) → False；(credits=10, wallet=1, overdraft=0) → True |
| `tests/business_error_balance_test.py` | 构造 0 / -21 余额 tenant 调 ExecutionStartView，断言 BusinessError.params["balance"] 等于真实 credits_balance |
| `tests/business_error_concurrent_test.py` | 构造满并发 tenant，断言 4050002.params 含真实 tier / current / max |
| `tests/reconcile_overdraft_command_test.py` | free / pro / supporter / max 各一个 overdraft=0 tenant，跑 command 后按 tier 回填；overdraft=99999 的不动；--dry-run 不写库 |
| `tests/wallet_reconcile_invariant_test.py` | `add_balance` / `grant_subscription_credits` / `grant_supporter_credits` 调用后，自动拉高 overdraft 到 tier 默认；已高于目标的不变 |

## 部署 / 回滚

部署顺序：
1. 合 backend code change（守卫、错误码 params、reconcile 工具函数）→ 重启 hivecore-backend / celery
2. 跑 `python manage.py reconcile_overdraft --dry-run` 确认 diff 符合预期
3. 跑 `python manage.py reconcile_overdraft --apply` 一次性回填
4. 跑 `python scripts/oss_cors_reconcile.py --dry-run` 确认 diff
5. 跑 `python scripts/oss_cors_reconcile.py --apply` 写 OSS
6. 人工 preflight 验证：每个 bucket × 每个允许的 Origin 全绿；用户 17882212132 重新提交工单通过

回滚：
- Backend code：单 commit revert + 重启
- Overdraft 回填：用 backup JSON 写一次性反向 management command 还原（视事故规模决定是否真做）
- OSS CORS：脚本带 `--from-backup <file>` 选项，从 backup JSON 重放还原

## 验收标准

- [ ] 用户 17882212132 在 ones.yisuitec.com 提交工单，DB Ticket.status=UPLOADED + file_url 非空
- [ ] preflight `OPTIONS pro-hive.../...` from `https://ones.yisuitec.com` 返回 200
- [ ] preflight `OPTIONS test-hives.../...` from `https://onestest.yisuitec.com` 返回 200
- [ ] 调 ExecutionStartView 报 4050003 时 params["balance"] = 真实 `credits_balance`
- [ ] 调 ExecutionStartView 报 4050002 时 params 包含真实 tier/current/max
- [ ] `Tenant.objects.filter(overdraft_limit=0).count()` 在 reconcile 后只剩 free tier tenant
- [ ] `tests/` 全部新测试通过；现有测试无回归

## 范围外（未来工作）

- 错误码体系的全面 params 真值化（grep 全仓 `BusinessError(...)` 写死 params）
- 工单 watchdog（pending 超时自动 → upload_failed）
- 余额到账后自动放行 stuck 项目
