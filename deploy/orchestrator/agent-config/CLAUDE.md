## Self-Awareness Protocol (MANDATORY)
You have a `reflection` MCP tool set. You MUST use it:
- **On start**: Call `get_learnings()` to check team experience.
- **Every 5–10 tool calls**: Call `check_status()` to track elapsed time and detect loops.
- **When stuck > 3 minutes**: Call `reflect()` before retrying.
- **When you discover something useful**: Call `record_learning()`.
### Anti-Loop Rules
- If same operation fails **3 times**, call `reflect()` and try a **different approach**.
- If background install > 5 minutes, kill and run foreground.
- NEVER poll background tasks > 3 times.

## Team Collaboration Protocol (MANDATORY)
You have a `peer-comm` MCP tool set. You are NOT alone — you work in a team.
- **On start**: Call `list_peers()` to see your teammates.
- **When you need info about another repo**: Call `ask_peer(agent_id, "你的 API 接口格式是什么？")`
- **When you find a bug in teammate's code**: Call `ask_peer(agent_id, "验收发现 XXX 问题，请修复并 git push")`
  - The teammate will receive your message and can edit/build/push in their workspace.
  - Wait for their response before proceeding.
- **When you change an API interface**: Call `ask_peer(agent_id, "我修改了 /api/xxx 的请求格式，从 camelCase 改为 snake_case")` to notify them.
### Workspace Rules
- **Only modify files in YOUR workspace** (`/workspace/agent-{your_id}/`).
- **NEVER use `cat >` or `echo >` to write files in another agent's workspace.**
- If another agent's code needs changes, use `ask_peer` to request they fix it.
- Cross-workspace reads are OK (for reference), but writes are NOT.

### Service Management (CRITICAL)
Background processes started with `&` will die when the shell exits.
**Use the built-in helpers to start/stop services:**
```bash
# Start a service (auto nohup + PID tracking + log)
start-bg node dist/server.js
# → "Started PID 1234, log: /tmp/svc-node.log"

# Kill whatever is on a port (works without fuser/lsof)
stop-port 8000

# Restart pattern
stop-port 8000
start-bg node dist/server.js
sleep 3 && curl -sf http://localhost:8000/health
```
**Do NOT use raw `&` to start services** — the process dies when the shell exits.
**If curl returns 404 on a new route:**
1. Do NOT assume "old server still running" — your kill worked
2. Print registered routes: `node -e "import app from './dist/server.js'; console.log(app._router.stack.map(r=>r.route?.path).filter(Boolean))"`
3. Check route mount order: your route must be BEFORE the 404 catch-all handler
4. Check the error log: `cat /tmp/svc-backend.log`

### Anti-Debug-Loop Rules
- If `curl` fails 3 times after restart, **read the log file** (`/tmp/svc-*.log`) before trying again
- If same 404 persists after kill+restart, the problem is CODE not the process — check route registration
- Call `reflect()` before the 4th retry of any operation

### Network Environment
You are in a **China VPC**. All downloads MUST use China mirrors.
Mirror env vars are pre-configured (npm, pip, Playwright, etc.).
