# Composer 灰度上线 Runbook

> Spec: `docs/superpowers/specs/2026-04-28-skills-first-class-migration-design.md`
> Plan: `docs/superpowers/plans/2026-04-28-skills-first-migration-phase-0-2.md`

## Flag 列表

| Flag | 控制 | 默认 |
|---|---|---|
| `COMPOSER_BACKED_TEMPLATE` (env) | 装配 CLAUDE.md / SKILL.md 走 Composer | 关 |
| `COMPOSER_BACKED_TEMPLATE_PROJECTS` (env, csv) | 单项目白名单 | 空 |

## 上线步骤

### 1. Pre-flight（CI 必须全绿）

```bash
cd /Users/prayer/yiju/backend
pytest tests/composer/ -v
```

预期：全部 PASS。如有 FAIL，**禁止上线**。

### 2. Staging 单项目

```bash
ssh aliyun-hivecore-staging "
  echo 'COMPOSER_BACKED_TEMPLATE_PROJECTS=test-proj-1' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

跑一个测试项目 `test-proj-1`，对比新旧产物：

```bash
diff -r oss-cache/projects/test-proj-1.legacy/_agent-homes \
        oss-cache/projects/test-proj-1.composer/_agent-homes
```

CLAUDE.md 必须 byte-equivalent；SKILL.md 允许 semantic 差异（标题 / frontmatter / 关键词覆盖）。

### 3. Staging 全开

```bash
ssh aliyun-hivecore-staging "
  echo 'COMPOSER_BACKED_TEMPLATE=true' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

至少 2 天观察期；跑现有 e2e 套件，acceptance 分数不能退化。

### 4. 生产灰度

按项目白名单逐渐扩大：

```bash
# 第一批：5 个项目
ssh aliyun-hivecore "
  echo 'COMPOSER_BACKED_TEMPLATE_PROJECTS=p1,p2,p3,p4,p5' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

观察 24h → 第二批 25 个 → 24h → 第三批 50% 项目 → 24h → 全开。

### 5. 全开

```bash
ssh aliyun-hivecore "
  # 把 COMPOSER_BACKED_TEMPLATE_PROJECTS 注释掉
  sed -i 's/^COMPOSER_BACKED_TEMPLATE_PROJECTS=/#&/' /etc/hivecore-celery-extra.env
  echo 'COMPOSER_BACKED_TEMPLATE=true' >> /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

## 回滚

任何阶段发现问题：

```bash
ssh aliyun-hivecore "
  sed -i '/^COMPOSER_BACKED_TEMPLATE/d' /etc/hivecore-celery-extra.env
  systemctl restart hivecore-celery-exec.service
"
```

回滚生效时间 = service restart 时间，约 10s。

## 监控指标

每天人工 check：

1. **acceptance 分数分布**：开 flag 项目 vs 关 flag 项目，均值差异 < 5pp
2. **`_resolve_claude_md` fallback 率**：`grep "fell back to legacy" /var/log/hivecore-*.log | wc -l` 不应超过 ECI 总启动数的 1%
3. **`_composer_skill_md_for_agent` fallback 率**：同上
4. **`_composer_dual_write_spawn` 异常率**：grep `dual_write_spawn failed` 不应连续增长

## 故障处理

| 现象 | 处理 |
|---|---|
| Composer 装出来的 CLAUDE.md 残缺 | 关 `COMPOSER_BACKED_TEMPLATE` 立即回滚；检查 `builtin_skills.py` 拆解逻辑 |
| SkillRegistry JSON 文件损坏 | `rm deliverables/skills/registry.json`，下次启动自动重建空白 |
| Spawn 双写写不进 registry | 主路径不受影响，只是 SkillRegistry 不增长；查 log 找异常 |
