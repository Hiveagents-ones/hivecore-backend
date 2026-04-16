---
name: service-manager
description:
  管理后台服务的启动、停止、重启。当你需要启动 node/python 服务并验证时使用此 skill。
  触发场景：启动开发服务器、运行 build 后启动服务验证、重启服务加载新代码、查看服务日志。
---

# Service Manager

管理后台服务进程。解决容器环境下后台进程管理的常见问题（进程残留、端口占用、kill 不掉）。

## 使用方法

```bash
# 启动服务（自动 nohup + PID 追踪 + 日志）
bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" start node dist/server.js --port 8000

# 停止端口上的服务（无需 fuser/lsof）
bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" stop 8000

# 重启（先 stop 再 start）
bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" restart node dist/server.js --port 8000

# 查看所有服务状态
bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" status

# 查看服务日志（最后 30 行）
bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" logs 8000
```

## 自验证流程

当你完成开发需要验证服务时：

1. **构建**
   ```bash
   npm run build 2>&1
   ```

2. **启动服务**
   ```bash
   bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" start node dist/server.js --port 8000
   ```

3. **验证健康端点**
   ```bash
   curl -sf http://localhost:8000/health && echo "OK"
   ```

4. **如果失败，查日志**
   ```bash
   bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" logs 8000
   ```

5. **修复后重启**
   ```bash
   bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" restart node dist/server.js --port 8000
   ```

## 常见问题

### curl 返回 404
问题在代码（路由注册），不是进程。查日志确认服务启动成功，然后检查路由配置。

### 端口被占用
```bash
bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" stop 8000
# 然后重新 start
```

### 服务启动后立即退出
查日志找到错误原因：
```bash
bash "$CLAUDE_SKILL_DIR/scripts/svc.sh" logs 8000
```
