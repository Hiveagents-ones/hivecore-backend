# Supporter 解耦 + 双时长袋订阅模型 设计文档

**日期**:2026-04-26
**适用范围**:HiveCore 后端订阅/计费/权益模型重构
**状态**:Brainstorm 已完成,待 implementation plan

---

## 背景

### 现状问题

1. **前后端定价完全不一致**(后端 `payments/serializers.py:13` vs 前端 `PricingModal.tsx:343-389`):

   | 套餐 | 前端展示 | 后端实际扣费 |
   |---|---|---|
   | pro | ¥50/月 | ¥29/月 |
   | supporter | ¥168 一次性 | ¥59/月(按月订阅处理) |
   | max | ¥200/月 | ¥99/月 |

2. **Supporter 语义被强行塞进 tier 字段**导致语义冲突:
   - `Tenant.tier` 是 CharField,只能存一个值,supporter 占用了它就覆盖了 pro/max
   - 前端 `OverviewHistory.tsx:524-533` 已实现 supporter 与其他 tier 的"叠加"展示(同时显示 Max 徽章 + supporter 编号),但**后端无法支持**
   - 现有 `_handle_subscription` 把 `tenant.tier='supporter'` 会吃掉用户原本的 pro/max 订阅,1 个月后 `check_subscription_expiry` 还会把它降级到 free,只留 supporter_number

3. **历史数据异常**:
   - 现有 5 个 tier=max + 1 个 tier=pro 的 tenant 全部 `subscription_expires_at=None`、无 PaymentOrder 流水、无 supporter_number
   - 这些是手工改 DB 得来的(确认全部是测试账号),没走过支付回调
   - 业务层日志、Django admin log、WalletTransaction 都查不到 tier 变更痕迹

4. **`monthly_credits` 概念**:用户偏好积分**永不过期**,只有功能权限会过期。当前 `grant_monthly_credits` 按月发放的机制和这个偏好冲突。

### 目标

- **定价**以前端为准统一(¥50/¥168/¥200)
- **Supporter** 从 tier 解耦为正交的"永久身份 flag",可以与 pro/max 任意 tier 叠加
- 引入**双时长袋模型**:`pro_expires_at` 和 `max_expires_at` 两个独立时间戳,max 优先消费,max 延长时 pro 同步顺延
- **积分一次性发放**,功能权限按时长袋到期自然失效
- 6 个手工 tenant 在 migration 中保留 max 永久(写入 `INTERNAL_TEST_PHONES` 白名单)
- **前端零改动**:后端 quota API 保持兼容,新字段为可选信息

---

## 核心模型

### 状态变量(Tenant 上的真实字段)

```
pro_expires_at:  DateTime | null   # pro 时长袋到期时刻(已含 max 顺延)
max_expires_at:  DateTime | null   # max 时长袋到期时刻
supporter_number: str    | null   # 永久身份编号(已有字段,不动)
```

`tier` / `subscription_expires_at` / `last_monthly_grant_at` 字段全部**删除**。

### 派生属性(@property)

```python
@property
def effective_tier(self) -> str:
    now = timezone.now()
    if self.max_expires_at and self.max_expires_at > now: return 'max'
    if self.pro_expires_at and self.pro_expires_at > now: return 'pro'
    return 'free'

@property
def is_supporter(self) -> bool:
    return self.supporter_number is not None

@property
def subscription_expires_at(self) -> datetime | None:
    """最远到期时刻 = 全部订阅时长耗尽的日期。
    用于前端"有效时间"展示的向后兼容。
    """
    candidates = [t for t in (self.pro_expires_at, self.max_expires_at) if t]
    return max(candidates) if candidates else None
```

### 购买规则(`_handle_subscription` 派发)

| 商品 | 时长袋更新 | 顺延 | 一次性积分 | 其他 |
|---|---|---|---|---|
| **pro × N 月** | `pro_expires_at = max(now, pro_expires_at or now) + N×30d` | — | `+N × 500 credits` | — |
| **max × N 月** | `max_expires_at = max(now, max_expires_at or now) + N×30d` | `pro_expires_at` 若 `> now` 则 `+= N×30d` | `+N × 2000 credits` | — |
| **supporter** | `max_expires_at = max(now, max_expires_at or now) + 30d` | `pro_expires_at` 若 `> now` 则 `+= 30d` | `+1680 credits` | 分配 `supporter_number`(永久,首次购买,限量 100 份) |

**关键规则**:

- `max(now, expires_at or now)` 语义:订阅可叠加(还在期内则从期末加,过期则从今天加)
- **过期 pro 不复活**:买 max 顺延时,只有 `pro_expires_at > now`(仍 active)才顺延;已过期的 pro 不会被加回去,也不会"复活"
- **pro 不反向顺延 max**:买 pro 不会影响 `max_expires_at`(pro 消费时 max 已经被吃完了)
- **supporter 强制 1 个月 max**:`_handle_subscription` 内对 supporter **写死** `delta = relativedelta(months=1)`,**不读** `order.subscription_months`(双重防御 serializer 已强制的 months=1)

---

## 详细设计

### 1. Tenant 模型变更

**新增字段**:

```python
pro_expires_at = models.DateTimeField(null=True, blank=True, verbose_name='Pro 时长到期')
max_expires_at = models.DateTimeField(null=True, blank=True, verbose_name='Max 时长到期')
```

**删除字段**:

- `tier` (替换为 `@property effective_tier`)
- `subscription_expires_at` (替换为 `@property subscription_expires_at` 派生)
- `last_monthly_grant_at` (按月发放机制取消)

**枚举删除**:

- 整体删除 `Tenant.Tier`(`FREE / PRO / SUPPORTER / MAX`)。`PaymentOrder.subscription_tier` 内部维护自己的 choices(`pro / supporter / max`)。

**注**:`monthly_credits` 字段语义改为"按购买月数发放的积分单价",**字段名不改**(降低本次改动面),代码中加注释说明。改名列入 followup。

### 2. PaymentOrder 模型

- `subscription_tier` choices **保持** `[('pro', 'Pro'), ('supporter', 'Supporter'), ('max', 'Max')]`(supporter 仍然是一种可购买商品)
- 其他字段不动

### 3. 定价表

`payments/serializers.py:SUBSCRIPTION_PRICES`:

```python
SUBSCRIPTION_PRICES = {
    'pro':       Decimal('50.00'),    # ¥/月
    'supporter': Decimal('168.00'),   # ¥一次性
    'max':       Decimal('200.00'),   # ¥/月
}
```

### 4. tier_config 改造

**操作**:

- `_TIER_MAP` 删除 `'supporter'` 项
- supporter 的 4 个标志位提取为独立常量:

```python
SUPPORTER_OVERLAY = {
    'has_supporter_badge': True,
    'has_early_access': True,
    'has_direct_feedback': True,
    'has_supporter_wall': True,
}
```

- 新增 `get_effective_limits(tenant)`:基础按 `effective_tier`,is_supporter 时用 `dataclasses.replace(base, **SUPPORTER_OVERLAY)` 叠加 overlay
- 旧的 `get_tier_limits(tier_str)` 保留(仍按字符串 tier 取),所有 `get_tier_limits(tenant.tier)` 的调用方改为 `get_effective_limits(tenant)`

### 5. Wallet 发放函数

废弃 `grant_monthly_credits`(及 `last_monthly_grant_at` 字段),改为两个一次性发放函数:

```python
def grant_subscription_credits(tenant: 'Tenant', tier: str, months: int) -> 'WalletTransaction | None':
    """订阅购买时一次性发放 N × tier 单价积分。"""
    limits = get_tier_limits(tier)  # 注意:用 tier 字符串,不是 tenant
    credits = limits.monthly_credits * months
    if credits <= 0: return None
    cny_equivalent = Decimal(str(credits)) / 10
    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
        tenant.credits_balance += credits
        tenant.wallet_balance += cny_equivalent
        tenant.save(update_fields=["credits_balance", "wallet_balance", "updated_at"])
        return WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=DEPOSIT,
            amount=cny_equivalent,
            credits_amount=credits,
            balance_after=tenant.wallet_balance,
            credits_balance_after=tenant.credits_balance,
            description=f"Subscription credits ({tier} × {months}mo): +{credits}",
            source="subscription",
        )

def grant_supporter_credits(tenant: 'Tenant') -> 'WalletTransaction':
    """Supporter 购买时一次性发放 1680 积分。"""
    credits = 1680
    cny_equivalent = Decimal('168')
    with transaction.atomic():
        tenant = Tenant.objects.select_for_update().get(pk=tenant.pk)
        tenant.credits_balance += credits
        tenant.wallet_balance += cny_equivalent
        tenant.save(update_fields=["credits_balance", "wallet_balance", "updated_at"])
        return WalletTransaction.objects.create(
            tenant=tenant,
            transaction_type=DEPOSIT,
            amount=cny_equivalent,
            credits_amount=credits,
            balance_after=tenant.wallet_balance,
            credits_balance_after=tenant.credits_balance,
            description=f"Supporter one-time credits: +{credits}",
            source="supporter",
        )
```

**Pre-flight check**:开工前 grep `WalletTransaction.source` 是否有 choices 限制;若是 `TextChoices` 则需要新增 `SUPPORTER = 'supporter'` 项。

### 6. 支付回调重写

`payments/views.py:_handle_subscription`(整段重写):

```python
@staticmethod
def _handle_subscription(order):
    from dateutil.relativedelta import relativedelta
    from tenants.models import Tenant
    from tenants.wallet import grant_subscription_credits, grant_supporter_credits

    tenant = Tenant.objects.select_for_update().get(pk=order.tenant_id)
    now = timezone.now()
    tier = order.subscription_tier
    save_fields = ['updated_at']

    if tier == 'pro':
        months = order.subscription_months
        delta = relativedelta(months=months)
        base = max(now, tenant.pro_expires_at or now)
        tenant.pro_expires_at = base + delta
        save_fields.append('pro_expires_at')
        grant_subscription_credits(tenant, 'pro', months)

    elif tier == 'max':
        months = order.subscription_months
        delta = relativedelta(months=months)
        # max 时长袋叠加
        base = max(now, tenant.max_expires_at or now)
        tenant.max_expires_at = base + delta
        save_fields.append('max_expires_at')
        # pro 顺延(仅 active 时)
        if tenant.pro_expires_at and tenant.pro_expires_at > now:
            tenant.pro_expires_at = tenant.pro_expires_at + delta
            save_fields.append('pro_expires_at')
        grant_subscription_credits(tenant, 'max', months)

    elif tier == 'supporter':
        # 双重防御:已是 supporter 拒单
        if tenant.supporter_number:
            raise ValueError(f"Tenant {tenant.id} already supporter (#{tenant.supporter_number})")
        # supporter 强制 1 个月 max,忽略 order.subscription_months
        delta = relativedelta(months=1)
        # max += 1mo
        base = max(now, tenant.max_expires_at or now)
        tenant.max_expires_at = base + delta
        save_fields.append('max_expires_at')
        # pro 顺延
        if tenant.pro_expires_at and tenant.pro_expires_at > now:
            tenant.pro_expires_at = tenant.pro_expires_at + delta
            save_fields.append('pro_expires_at')
        # 分配 supporter_number(限量 100,锁全局避免竞态)
        next_no = _allocate_supporter_number()  # 见下
        tenant.supporter_number = f"{next_no:03d}"
        save_fields.append('supporter_number')
        grant_supporter_credits(tenant)

    tenant.save(update_fields=save_fields)
    logger.info(
        f"[Subscription] Activated {tier} for tenant {tenant.id}, "
        f"pro_until={tenant.pro_expires_at}, max_until={tenant.max_expires_at}"
    )
```

### 7. Supporter Number 并发安全分配

现有代码 `Max('supporter_number') + 1` 在并发下有竞态(两个 tenant 同时下 supporter 单可能拿到同一编号)。`supporter_number` 字段已有 `unique=True` 约束,后写入会因 IntegrityError 失败 —— 利用这个 + 外层 retry 兜底。

```python
class SupporterSoldOutError(Exception): ...

def _allocate_supporter_number() -> int:
    """递增分配下一个编号(无内部锁;并发竞态由 unique 约束 + 外层 retry 兜底)。"""
    SUPPORTER_LIMIT = 100
    last = (Tenant.objects
        .exclude(supporter_number__isnull=True)
        .exclude(supporter_number='')
        .aggregate(max_no=Max('supporter_number')))
    next_no = int(last['max_no'] or '0') + 1
    if next_no > SUPPORTER_LIMIT:
        raise SupporterSoldOutError("Supporter is sold out (100/100)")
    return next_no
```

外层 `_handle_subscription` 在 supporter 分支用 retry-on-conflict 包裹 allocate+save:

```python
for attempt in range(3):
    try:
        next_no = _allocate_supporter_number()
        tenant.supporter_number = f"{next_no:03d}"
        tenant.save(update_fields=save_fields)
        break
    except IntegrityError as e:
        if 'supporter_number' in str(e).lower() and attempt < 2:
            tenant.refresh_from_db()  # 重读最新已分配编号
            continue
        raise
```

生产 100 份限量预计不会高并发,2 次 retry 足够。serializer 层的"已售罄"前置检查作为快速路径(不进 _handle_subscription 就拒掉)。

### 8. CreateOrderSerializer 校验

`payments/serializers.py:CreateOrderSerializer.validate`:

```python
if order_type == 'subscription':
    tier = attrs.get('subscription_tier')
    if not tier:
        raise serializers.ValidationError({'subscription_tier': 'Required for subscription orders.'})

    if tier == 'supporter':
        # 强制 months=1
        attrs['subscription_months'] = 1
        # 重购拦截
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            tenant = request.user.tenant_profile.tenant
            if tenant.supporter_number is not None:
                raise serializers.ValidationError({
                    'subscription_tier': f"You're already a supporter (#{tenant.supporter_number}). This tier cannot be repurchased."
                })
            # 售罄检查
            from tenants.models import Tenant
            current_supporters = Tenant.objects.exclude(supporter_number__isnull=True).count()
            if current_supporters >= 100:
                raise serializers.ValidationError({
                    'subscription_tier': "Supporter is sold out (100/100)."
                })

    months = attrs.get('subscription_months', 1)
    price = SUBSCRIPTION_PRICES.get(tier)
    if not price:
        raise serializers.ValidationError({'subscription_tier': f'Invalid tier: {tier}'})
    attrs['amount_cny'] = price * months
```

### 9. 定时任务

- `tenants/tasks.py:check_subscription_expiry`:不再 update tier 字段(字段没了),`effective_tier` 自然按时间戳派生。该 task 的功能转为"过期通知/审计日志"——枚举 `pro_expires_at <= now` 或 `max_expires_at <= now` 且最近发生过的 tenant,记日志。具体行为本次保留为 noop 占位,followup 设计通知机制。
- `send_expiry_reminders`:查 `pro_expires_at` 或 `max_expires_at` 在未来 3 天内到期的 tenant,记日志。同上,通知渠道是 followup。

### 10. 后端 quota API 暴露字段

`tenants/views.py` 的 quota endpoint(L100, L129, L546)返回:

```json
{
  "tier": "max",                          // effective_tier 派生
  "supporter_number": "042",
  "is_supporter": true,                   // 新增
  "subscription_expires_at": "2026-...",  // max(pro, max) 派生,语义=全部到期日
  "pro_expires_at": "2026-05-26T...",     // 新增,可为 null
  "max_expires_at": "2026-05-26T...",     // 新增,可为 null
  "limits": { ... }                       // 来自 get_effective_limits(tenant)
}
```

### 11. 替换清单(机械替换)

约 20 处 `tenant.tier` 读取改为 `tenant.effective_tier`:

| 文件 | 处数 |
|---|---|
| `tenants/guards.py` | 4 |
| `tenants/views.py` | 3 |
| `tenants/wallet.py` | 2 (剩余) |
| `tenants/management/commands/init_wallets.py` | 1 |
| `payments/views.py` | `_handle_subscription` 整段重写;L288 (`tenant.tier == order.subscription_tier`) 与 L301 (`Tenant.Tier.SUPPORTER, Tenant.Tier.MAX`) 在重写中**消失**(新逻辑直接看 expires_at,不再做 tier 比较) |
| `execution/views.py` | 1 |
| `execution/mcp_server.py` | 3 |
| `api/views.py` | 1 |
| `api/services/s3_upload.py` | 1 |
| `admin_api/views.py` | 1 |
| `authentication/backends.py` | 2 |

ORM filter `tier=...` 只有 2 处(`tenants/tasks.py:29, 72`),都在 task 改写中消失。

### 12. 数据 Migration

单一 migration: `tenants/migrations/00XX_subscription_buckets.py`

```python
from django.db import migrations, models
from datetime import datetime
from django.utils.timezone import make_aware

INTERNAL_TEST_PHONES = {
    '18721750957', '18893215779', '15312909181',
    '13966037203', '15715791177', '13390592386',
}

def migrate_data(apps, schema_editor):
    Tenant = apps.get_model('tenants', 'Tenant')
    PaymentOrder = apps.get_model('payments', 'PaymentOrder')
    TenantMember = apps.get_model('tenants', 'TenantMember')

    far_future = make_aware(datetime(9999, 12, 31, 23, 59, 59))

    for t in Tenant.objects.all():
        owner = TenantMember.objects.filter(tenant=t, role='owner').select_related('user').first()
        phone = owner.user.username.removeprefix('phone_') if owner else None

        if phone in INTERNAL_TEST_PHONES:
            t.max_expires_at = far_future
        elif t.tier == 'pro' and t.subscription_expires_at:
            t.pro_expires_at = t.subscription_expires_at
        elif t.tier == 'max' and t.subscription_expires_at:
            t.max_expires_at = t.subscription_expires_at
        # tier='free' 或 expires_at=None 的:全 null,留空

        t.save(update_fields=['pro_expires_at', 'max_expires_at'])

    # 作废所有 pending 订单(Q9 选项 2);已 paid / expired / cancelled 订单不动
    PaymentOrder.objects.filter(status='pending').update(status='cancelled')


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '<previous>'),
        ('payments', '<previous>'),
    ]
    operations = [
        migrations.AddField(model_name='tenant', name='pro_expires_at',
            field=models.DateTimeField(null=True, blank=True)),
        migrations.AddField(model_name='tenant', name='max_expires_at',
            field=models.DateTimeField(null=True, blank=True)),
        migrations.RunPython(migrate_data, reverse_code=migrations.RunPython.noop),
        migrations.RemoveField(model_name='tenant', name='tier'),
        migrations.RemoveField(model_name='tenant', name='subscription_expires_at'),
        migrations.RemoveField(model_name='tenant', name='last_monthly_grant_at'),
    ]
```

**Pre-migration verify**(deploy 前在 staging/prod 各跑一遍):

```python
# 6 个测试账号在数据库里都能匹配到
from django.contrib.auth import get_user_model
expected = [f"phone_{p}" for p in INTERNAL_TEST_PHONES]
matched = get_user_model().objects.filter(username__in=expected).count()
assert matched == 6, f"INTERNAL_TEST_PHONES expected 6 matches, got {matched}"
```

---

## 测试覆盖

### 单元测试

- `Tenant.effective_tier`:
  - 双 null → `free`
  - `pro_expires_at > now`,`max_expires_at = null` → `pro`
  - `max_expires_at > now`,`pro_expires_at < now` → `max`
  - 双 active → `max`(优先)
  - 边界(精确到秒) → 过期那一秒判 `>` 而非 `>=`
- `Tenant.is_supporter`:`supporter_number != null` 等价
- `Tenant.subscription_expires_at`(派生):空 → null;一个有值 → 该值;两个 → max

### `_handle_subscription` 集成测试

- 买 pro × 1 月、3 月、12 月:积分 = 500/1500/6000;`pro_expires_at = now + N*30d`
- 买 pro,已有 pro 15d:`pro_expires_at = T+15d + N*30d`
- 买 max × 1 月:`max_expires_at = now + 30d`,积分 +2000;无 pro 不顺延
- 买 max × 1 月,已有 pro 15d:max += 30d,**pro 顺延 += 30d**
- 买 max × 1 月,已有 pro 已过期 -5d:max += 30d,**pro 不复活**(保持过期)
- 买 supporter,无 max 无 pro:max += 30d,credits +1680,supporter_number 分配
- 买 supporter,已有 max 15d、pro 20d:max += 30d → 45d;**pro 顺延 += 30d**
- 买 supporter,已是 supporter → ValidationError
- 买 supporter 第 101 个 → "sold out" ValidationError
- 买 supporter 时 `subscription_months=12` → 仍按 1 月处理(忽略输入)

### Migration 测试

- 6 个 INTERNAL_TEST_PHONES 中的账号 → `max_expires_at = 9999-12-31`
- 普通 tier=pro + 有 expires_at → `pro_expires_at` 复制
- 普通 tier=max + 有 expires_at → `max_expires_at` 复制
- 普通 tier=free → 双 null
- pending 订单 → cancelled
- 已 paid 订单 → 不动

### 并发竞态测试(supporter_number)

- 2 个并发 supporter 下单 → 拿到不同编号(IntegrityError 兜底 retry 至少 1 次成功)

---

## 部署策略(Q10 选项 I:一次性切换)

1. **Pre-flight on staging**:
   - Pre-migration verify 脚本通过(6 个白名单账号在 DB 中存在)
   - `WalletTransaction.source` choices 检查
   - 单元测试 + 集成测试全绿
2. **生产部署**:
   - 备份 RDS(常规)
   - 部署 backend 代码 + 跑 migration(112 行,锁表瞬间)
   - 重启 `hivecore-backend` / `hivecore-celery` / `hivecore-celery-exec`
3. **Post-deploy spot check**(必须):
   - 6 个 INTERNAL_TEST_PHONES 的 tenant `effective_tier == 'max'`
   - 全部 free tenant `effective_tier == 'free'`
   - 总订单状态:pending → cancelled 数量正确
   - 抽 1 个测试账号下一笔订阅订单(¥50 / ¥168 / ¥200),走完支付流程,验证 expires_at 更新正确

**回滚策略**:migration 自带 `reverse_code=migrations.RunPython.noop`,字段回填需要手动恢复(从 RDS 备份)。建议**部署前留 30 分钟观察窗口**,确认无业务异常再继续。

---

## 已知限制 / 非本次 scope

- **现有资源 grandfather**:tier 降级时(max → pro → free),已超额的资源(如 pro 限额是 20 项目,但用户在 max 时建了 50 个)**保持现行行为**:不主动删,新建受限。这是已有 SaaS 行为,不在本次 scope。
- **`monthly_credits` 字段名误导**:语义改了但名字没改,代码注释会标注。**改名**列入 followup,需要 model + tier_config 多处一并改。
- **退款 / 已支付订单撤销**:超出本次 scope,future work。
- **Admin 后台手动加时长工具**:给客服用,future work。
- **Supporter 售罄前端展示**:Pricing 页应根据 `is_supporter` 禁用 supporter 卡片(防呆),且根据当前已分配 supporter_number 数显示"剩余份数"。本次 spec 后端已就绪,前端改动列入 followup。

---

## Followups(显式 list)

| # | 项 | 备注 |
|---|---|---|
| 1 | 前端 Pricing 页根据 `is_supporter` 禁用 supporter 卡片 | 防呆,后端已 ValidationError 兜底 |
| 2 | 前端 Pricing 页显示 supporter 剩余份数(`100 - count`) | 营销 + 防呆 |
| 3 | 前端 Overview 页双时长展示 | 用新字段 `pro_expires_at` / `max_expires_at` |
| 4 | `monthly_credits` 字段改名为 `credits_per_month` | 语义清晰化,model + tier_config 多处 |
| 5 | 过期通知机制 | `check_subscription_expiry` task 当前是 noop,需要设计渠道(邮件/站内信/SMS) |
| 6 | 退款 + 已支付订单撤销逻辑 | 商业策略 + 财务流程 |
| 7 | Admin 后台"手动加时长"工具 | 客服赠送 / 客户投诉处理 |
| 8 | e2e 测试账号 15312909181 在 free 限额下覆盖付费场景 | 当前 6 个测试账号都是 max 永久,e2e 流程没问题;但完整覆盖需要 free → 订阅升级路径 |

---

## 决策记录

| Q | 决策 | 备注 |
|---|---|---|
| Q1 | 1 个月 Max 权益用方案 A:`max_expires_at` 字段 + 顺延 pro | 单一真相源 |
| Q2.1 | 顺延只对 pro 生效,pro 延长不影响 max | 不对称(pro 在 max 期间不被消耗) |
| Q2.2 | 过期 pro 不复活(选 a) | max 顺延仅在 pro active 时生效 |
| Q3.1 | supporter 1680 积分一次性,不可重购 | supporter_number 已存在则拒单 |
| Q3.2 | 积分按购买月数一次性发放,无过期 | 只有功能权限有过期 |
| Q4 | tier 字段彻底删除,`@property effective_tier` 派生 | 单一真相源 |
| Q5 | 6 个手工 tenant 全部保留 max 永久(`9999-12-31`) | 都是测试账号 |
| Q6 | API 兼容方案(1):tier 仍返回 effective_tier,前端 0 改动 | 新增 pro_expires_at / max_expires_at / is_supporter 字段 |
| Q7 | Supporter 重购拒单(方案 A) | serializer + _handle_subscription 双重防御 |
| Q8 | Tenant.Tier enum 整体删除;PaymentOrder.subscription_tier choices 保留含 supporter | |
| Q9 | Migration 时作废所有 pending 订单 | 用户重新下单按新价 |
| Q10 | 部署一次性切换(选项 I) | DB 行数小,锁表风险接近零 |
