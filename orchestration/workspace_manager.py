# -*- coding: utf-8 -*-
"""Workspace Manager — git repo lifecycle for multi-agent execution.

Supports two modes:

**Delivery Repo mode** (push/pull — preferred)::

    wm = WorkspaceManager(worktree_base="/workspace")
    wm.init_delivery_repo()

    # Scaffold agent gets a clone, pushes initial structure
    scaffold_dir = wm.create_agent_clone("scaffold", "scaffold")

    # Work agents get clones — each pushes independently
    wm.create_agent_clone("backend", "backend-developer")
    wm.create_agent_clone("frontend", "frontend-developer")

    # Agents push/pull via git (handled by Claude Code + CLAUDE.md)
    # No merge phase needed — conflicts resolved at push time

    delivery_dir = wm.clone_for_acceptance("/workspace/delivery")
    files = wm.list_files(delivery_dir)

**Legacy Worktree mode** (branch + merge)::

    wm = WorkspaceManager(repo_dir="/workspace/repo")
    wm.init_repo()
    wm.create_worktree("backend")
    result = wm.merge_all()
    wm.cleanup()
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# Port for git daemon serving bare repos to agent containers.
# Agents use git://localhost:9418/{repo}.git as remote URL.
GIT_DAEMON_PORT = 9418


def _build_peer_comm_settings(agent_id: str, agent_role: str) -> dict:
    """Build .claude/settings.local.json content that wires peer-comm hooks.

    Each hook is invoked with explicit AGENT_ID + AGENT_ROLE env injection so
    it can resolve cursor files and role-aware messaging without depending
    on process env leakage.

    Args:
        agent_id (``str``):
            The unique identifier for this agent container.
        agent_role (``str``):
            The role name for this agent (e.g. ``"backend"``,
            ``"frontend"``).

    Returns:
        ``dict``:
            Dict suitable for ``json.dump`` into
            ``.claude/settings.local.json``.
    """
    return {
        "hooks": {
            "SessionStart": [{
                "hooks": [{
                    "type": "command",
                    "command": (
                        f"AGENT_ID={agent_id} AGENT_ROLE={agent_role} "
                        f"/opt/agent/hooks/session-start.sh"
                    ),
                }],
            }],
            "UserPromptSubmit": [{
                "hooks": [{
                    "type": "command",
                    "command": (
                        f"AGENT_ID={agent_id} "
                        f"/opt/agent/hooks/user-prompt-submit.sh"
                    ),
                }],
            }],
            "PreToolUse": [
                {
                    # Bash added: round 152 UI designer used `mv` (a
                    # Bash tool call) to move /workspace/shared into
                    # frontend/shared, which slipped past an
                    # Edit|Write-only matcher.  v119.14 extension:
                    # shared-readonly-guard now ALSO rejects non-owner
                    # writes that fabricate API contract files (e.g.
                    # apiVersionConfig.ts) inside their own repo.
                    "matcher": "Edit|Write|Bash",
                    "hooks": [{
                        "type": "command",
                        "command": (
                            f"AGENT_ROLE={agent_role} "
                            f"/opt/agent/hooks/shared-readonly-guard.sh"
                        ),
                    }],
                },
                {
                    # v119.14 — service-guard (Bash only, behavior
                    # match).  Blocks nohup/bare `&`/disown/setsid/
                    # tmux/screen detach — any language/framework.
                    # Forces services through `svc-start` so
                    # supervisord owns lifecycle + port alignment.
                    "matcher": "Bash",
                    "hooks": [{
                        "type": "command",
                        "command": (
                            f"AGENT_ROLE={agent_role} "
                            f"/opt/agent/hooks/service-guard.sh"
                        ),
                    }],
                },
                {
                    # image-guard — blocks PIL `Image.new(` /
                    # `ImageDraw.Draw(` placeholder generation, points
                    # the agent at mcp__multimodal__text_to_image.
                    # Registered HERE (not in sidecar _hooks.py
                    # settings.json) because this settings.local.json
                    # wholesale-overrides settings.json hook sections.
                    # Script ships via the code bundle: agent-config/
                    # hooks/*.sh → bundle agent/hooks/ → /opt/agent/
                    # hooks/ (push_code*.sh copies + chmod +x).
                    # Self-skips test files; IMAGE_GUARD_DISABLE=1 is
                    # the per-shell escape hatch.
                    "matcher": "Bash|Edit|Write|NotebookEdit",
                    "hooks": [{
                        "type": "command",
                        "command": (
                            "/opt/agent/hooks/pretool-image-guard.sh"
                        ),
                    }],
                },
                {
                    # v130 — contract-check-gate (Bash only, frontend
                    # only).  Intercepts `git commit` / `git push`,
                    # runs contract-check.py, blocks the commit
                    # (exit 2 + stderr report) on mismatches.
                    # Self-skips for non-frontend roles and for
                    # non-git Bash commands.  v129 evidence: prompt
                    # alone got 0 contract-check invocations across
                    # 3 rounds — frontend LLMs went straight to
                    # commit + push.
                    "matcher": "Bash",
                    "hooks": [{
                        "type": "command",
                        "command": (
                            f"AGENT_ROLE={agent_role} "
                            f"/opt/agent/hooks/contract-check-gate.sh"
                        ),
                    }],
                },
            ],
            "PostToolUse": [{
                "matcher": "Edit|Write",
                "hooks": [{
                    "type": "command",
                    "command": "/opt/agent/hooks/spec-validate.sh",
                }],
            }],
        },
    }


@dataclass
class MergeResult:
    """Result of merging agent branches into main.

    Attributes:
        success: Whether the merge completed without fatal errors.
        merged_branches: Branches that were successfully merged.
        conflict_branches: Branches that had merge conflicts.
        conflict_files: Files with conflicts (across all branches).
        merge_log: Raw git merge output for debugging.
    """

    success: bool = False
    merged_branches: list[str] = field(default_factory=list)
    conflict_branches: list[str] = field(default_factory=list)
    conflict_files: list[str] = field(default_factory=list)
    merge_log: str = ""


@dataclass
class ConflictInfo:
    """Detailed information about a merge conflict.

    Attributes:
        branch: The branch being merged that caused the conflict.
        agent_id: The agent that owns the conflicting branch.
        files: List of conflicting file paths.
        file_contents: Dict mapping file path -> content with conflict markers.
    """

    branch: str = ""
    agent_id: str = ""
    files: list[str] = field(default_factory=list)
    file_contents: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Templates injected into agent clones
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Single-repo templates
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# CLAUDE.md templates (role-specific, injected at clone root)
# ---------------------------------------------------------------------------

_AGENT_CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色。

## 网络环境

当前运行在中国大陆 VPC 网络，npm/pip 默认源不可达。
环境变量 `NPM_CONFIG_REGISTRY` 和 `PIP_INDEX_URL` 已设置国内镜像，
直接使用 `npm install` / `pip install` 即可。

## 前端 API 配置（重要）

前端调用后端 API 时**必须使用相对路径**（如 `/api/members`），
**禁止**使用 `http://localhost:8000/api/members` 这种绝对 URL。
同时配置 Vite dev server 代理：

```js
// vite.config.js
server: {{ proxy: {{ '/api': 'http://localhost:8000' }} }}
```

这样开发和预览部署环境都能正常工作。

## 自省与经验共享

你有一个 `reflection` MCP 工具集，**必须**使用它来保持自我意识：

- **任务开始时**: 调用 `get_learnings()` 查看团队经验，避免重复踩坑
- **每 5-10 个工具调用**: 调用 `check_status()` 检查耗时，防止陷入循环
- **发现有价值的信息时**: 调用 `record_learning()` 记录，帮助队友
- **卡住超过 3 分钟时**: 调用 `reflect()` 进行结构化反思，调整策略

## 工作流程

工作目录是一个 git clone，remote origin 指向共享交付仓库。
你的 `.claude/skills/` 目录包含以下 skill：

### 首轮（正常开发）
1. **/setup** — 开工前执行，读取团队契约和项目规范
2. 编写代码（你的核心工作）
3. **/verify** — 编码完成后执行，写 manifest + 自测服务
4. **/deliver** — 自测通过后执行，提交并推送代码

### 修复轮（收到修复任务时）
1. **/fix** — 根据验收反馈定向修复，保护已通过需求
2. **/verify** — 重新验证
3. **/deliver** — 提交推送

### 紧急修复（环境问题）
- **/env-fix** — 只修复构建/启动问题，不改业务逻辑

## Git 规则

- 禁止: `git push --force`, `git rebase`, `git reset --hard`
- **禁止修改 git remote** — 不要执行 `git remote set-url`、`git remote add` 等
- origin 指向本地共享仓库，**不是 GitHub**，不要修改
- 只 `git add` 你创建或修改的文件，不要 `git add -A`
- 安装依赖后确认 node_modules/、__pycache__/ 等在 .gitignore 中
- 其他 Agent 也在向同一个仓库推送，push 前先 pull：

```bash
# 推送代码的标准流程
git add -A && git commit -m "feat: 你的改动描述"
git pull --no-rebase origin main   # 先拉取队友的最新代码
git push origin main
```

- 如果 pull 后出现冲突（`<<<<<<<` 标记），说明你和队友改了同一个文件，\
  这是正常的。读懂双方代码，合并保留两边功能：

```bash
# 冲突解决流程
# 1. 打开冲突文件，阅读 <<<<<<< 和 >>>>>>> 之间的两段代码
# 2. 理解"我的版本"和"队友的版本"各自的意图
# 3. 写出合并版本，保留双方的功能代码
# 4. 删除所有冲突标记
git add <已解决的文件>
git commit -m "merge: resolve conflict with teammate"
git push origin main
```

## 团队协作（API 协商）

你有 `ask_peer` 和 `list_peers` MCP 工具，用于跨仓库协作。

**当你需要调用其他仓库的 API 时（你是 consumer）**：
1. 先检查 `/workspace/shared/contracts/` 是否有该端点的详细 schema
2. 如果有 → 按 schema 编码
3. 如果没有或字段格式不明确 → `ask_peer` 问 provider：
   "GET /api/apps 的返回格式是什么？字段名和类型？"
4. 对方已实现 → 告诉你实际格式；未实现 → 告诉你计划格式
5. 把协商结果写入 `/workspace/shared/contracts/` 供双方参考

**当你实现了 API 端点时（你是 provider）**：
1. 实现完成后，把实际的请求/响应 schema 写入 `/workspace/shared/contracts/`
2. 如果和之前约定不一致，`ask_peer` 通知 consumer 约定已变更
"""

_SCAFFOLD_CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，负责创建项目初始结构。

## 网络环境

当前运行在中国大陆 VPC 网络，npm/pip 默认源不可达。
环境变量 `NPM_CONFIG_REGISTRY` 和 `PIP_INDEX_URL` 已设置国内镜像，
直接使用 `npm install` / `pip install` 即可。

## 自省与经验共享

你有一个 `reflection` MCP 工具集，**必须**使用它来保持自我意识：

- **任务开始时**: 调用 `get_learnings()` 查看团队经验，避免重复踩坑
- **每 5-10 个工具调用**: 调用 `check_status()` 检查耗时，防止陷入循环
- **发现有价值的信息时**: 调用 `record_learning()` 记录，帮助队友
- **卡住超过 3 分钟时**: 调用 `reflect()` 进行结构化反思，调整策略

## Git 工作流

工作目录是一个 git clone，remote origin 指向共享交付仓库。

- 每完成一个子任务就提交并推送，保持小粒度
- 推送: `git push origin main`
- 只 `git add` 你创建或修改的文件，不要 `git add -A`

## .gitignore（必须）

项目根目录必须包含 `.gitignore`，至少排除以下内容：

```
node_modules/
__pycache__/
dist/
build/
.next/
*.pyc
.env
.venv/
venv/
.cache/
*.log
```
"""

# ---------------------------------------------------------------------------
# Composer flag helper — resolves CLAUDE.md from template or Composer
# ---------------------------------------------------------------------------


def _resolve_claude_md(
    *, template: str | None, role: str, project_id: str | None = None,
) -> str:
    """根据 template 和 flag 决定 CLAUDE.md 内容。

    Flag OFF 路径：完全等价于现有 get_template 字符串。
    Flag ON 路径：通过 Composer 装配，Phase 0 byte-equivalent 已守门。

    Args:
        template (`str | None`):
            Agent template name (e.g. ``"code-frontend"``); ``None`` for
            scaffold/generic agents.
        role (`str`):
            Agent role label (substituted into ``{role}`` placeholder).
        project_id (`str | None`, optional):
            Project ID for per-project flag rollout. Defaults to ``None``.

    Returns:
        `str`:
            CLAUDE.md content ready to write to the agent's workspace.
    """
    if role in ("scaffold", "architect", "planner"):
        return _SCAFFOLD_CLAUDE_MD.format(role=role)

    if not template:
        return _AGENT_CLAUDE_MD.format(role=role)

    try:
        from orchestration.composer.feature_flags import composer_backed_template_enabled
        if composer_backed_template_enabled(project_id=project_id):
            from orchestration.composer.composer import Composer
            from orchestration.composer.builtin_skills import BUILTIN_SKILLS
            from orchestration.composer.parity import preset_for_legacy_template
            from orchestration.composer.skill_registry import SkillRegistry
            reg_path = os.environ.get(
                "HIVECORE_SKILL_REGISTRY_PATH",
                "deliverables/skills/registry.json",
            )
            registry = SkillRegistry.load(reg_path)
            preset = preset_for_legacy_template(template, role=role)
            if preset is not None:
                composer = Composer(registry=registry, builtin_skills=BUILTIN_SKILLS)
                out = composer.assemble(preset)
                if out.claude_md.strip():
                    return out.claude_md
    except Exception:  # 安全 fallback：任何异常退回老路径
        logger.warning(
            "[Composer] _resolve_claude_md fell back to legacy",
            exc_info=True,
        )
    from orchestration.agent_templates import get_template
    return get_template(template, role=role)


class WorkspaceManager:
    """Manage git repositories for multi-agent execution.

    Supports two modes:

    1. **Delivery repo** (push/pull): A bare repo acts as shared remote.
       Each agent gets an independent clone and pushes to main.
       Conflicts are resolved by the agent at push time (via pull).

    2. **Legacy worktree** (branch + merge): Agents work on branches,
       merged by orchestrator after completion.

    Args:
        repo_dir: Path to the main git repository (legacy mode).
        worktree_base: Parent directory for clones / worktrees.
            Defaults to sibling of repo_dir (e.g. /workspace/).
    """

    def __init__(
        self,
        repo_dir: str = "/workspace/repo",
        worktree_base: str | None = None,
        project_id: str = "",
    ) -> None:
        self.repo_dir = repo_dir
        self.worktree_base = worktree_base or str(
            Path(repo_dir).parent
        )
        self._project_id = project_id
        self.delivery_repo: str = ""  # default bare repo (single-repo compat)
        self._delivery_repos: dict[str, str] = {}  # name -> bare repo path
        self._clones: dict[str, str] = {}     # agent_id -> clone root
        self._worktrees: dict[str, str] = {}  # agent_id -> worktree path
        self._branches: dict[str, str] = {}   # agent_id -> branch name
        self._agent_repos: dict[str, list[str]] = {}  # agent_id -> repo names

    # ------------------------------------------------------------------
    # Repository initialisation
    # ------------------------------------------------------------------

    def init_repo(self) -> None:
        """Initialise a fresh git repository with an empty initial commit.

        Safe to call multiple times — skips if .git already exists.
        """
        os.makedirs(self.repo_dir, exist_ok=True)

        if os.path.isdir(os.path.join(self.repo_dir, ".git")):
            logger.info("Git repo already exists at %s", self.repo_dir)
            return

        self._run_git("init")
        self._run_git("config", "user.email", "agent@hivecore.local")
        self._run_git("config", "user.name", "HiveCore Agent")

        # Create initial empty commit so branches can diverge
        self._run_git("commit", "--allow-empty", "-m", "initial commit")

        logger.info("Initialised git repo at %s", self.repo_dir)

    # ------------------------------------------------------------------
    # Delivery repo (push/pull model)
    # ------------------------------------------------------------------

    def init_delivery_repo(self, name: str = "main") -> str:
        """Create a bare git repository as a shared delivery remote.

        Can be called multiple times with different names to create
        separate repos (e.g. ``"frontend"``, ``"backend"``).
        Single call with default ``"main"`` for monorepo projects.

        Args:
            name (``str``):
                Repository name. Used as directory stem (``{name}.git``).

        Returns:
            ``str``:
                Absolute path to the bare repository.
        """
        repos_dir = os.path.join(self.worktree_base, "repos")
        os.makedirs(repos_dir, exist_ok=True)
        bare_path = os.path.join(repos_dir, f"{name}.git")

        if os.path.isdir(bare_path):
            logger.info("Delivery repo '%s' already exists at %s", name, bare_path)
            self._delivery_repos[name] = bare_path
            if not self.delivery_repo:
                self.delivery_repo = bare_path
            return bare_path

        os.makedirs(bare_path, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", bare_path],
            capture_output=True, text=True, check=True, timeout=30,
        )
        # Set default branch to main
        subprocess.run(
            ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
            cwd=bare_path,
            capture_output=True, text=True, check=True, timeout=10,
        )

        self._delivery_repos[name] = bare_path
        # Backward compat: first repo created becomes the default
        if not self.delivery_repo:
            self.delivery_repo = bare_path

        # Install pre-receive hook: reject pushes from unauthorized
        # agents.  The hook reads an allowed_agents file that gets
        # updated when create_agent_clone assigns repos.
        self._install_repo_access_hook(bare_path)

        # Allow git daemon to serve this repo (idempotent marker file)
        open(os.path.join(bare_path, "git-daemon-export-ok"), "w").close()

        logger.info("Delivery repo '%s' created at %s", name, bare_path)
        return bare_path

    def start_git_daemon(self) -> None:
        """Start ``git daemon`` to serve bare repos over the git protocol.

        Runs ``git daemon --enable=receive-pack`` in the background so
        that agent containers can push/pull via
        ``git://localhost:9418/{name}.git`` instead of needing a local
        filesystem mount to the bare repo volume.

        Safe to call multiple times — skips if already running.
        """
        repos_dir = os.path.join(self.worktree_base, "repos")
        if not os.path.isdir(repos_dir):
            logger.warning(
                "[GitDaemon] repos dir %s does not exist, skipping",
                repos_dir,
            )
            return

        if getattr(self, "_git_daemon_proc", None) is not None:
            if self._git_daemon_proc.poll() is None:
                logger.info("[GitDaemon] Already running (pid %d)", self._git_daemon_proc.pid)
                return

        # Enable export on all repos (git daemon requires this)
        for entry in os.listdir(repos_dir):
            repo_path = os.path.join(repos_dir, entry)
            if os.path.isdir(repo_path):
                marker = os.path.join(repo_path, "git-daemon-export-ok")
                if not os.path.exists(marker):
                    open(marker, "w").close()

        self._git_daemon_proc = subprocess.Popen(
            [
                "git", "daemon",
                "--reuseaddr",
                f"--port={GIT_DAEMON_PORT}",
                f"--base-path={repos_dir}",
                "--export-all",
                "--enable=receive-pack",
                repos_dir,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        # Readiness check — wait for port to accept connections
        import socket
        import time
        for attempt in range(20):
            try:
                with socket.create_connection(
                    ("127.0.0.1", GIT_DAEMON_PORT), timeout=0.5,
                ):
                    break
            except OSError:
                # Check if daemon died during startup
                if self._git_daemon_proc.poll() is not None:
                    stderr = self._git_daemon_proc.stderr.read().decode(
                        errors="replace",
                    )[:500]
                    logger.error(
                        "[GitDaemon] Died on startup (rc=%d): %s",
                        self._git_daemon_proc.returncode, stderr,
                    )
                    self._git_daemon_proc = None
                    return
                time.sleep(0.25)
        else:
            logger.warning(
                "[GitDaemon] Port %d not ready after 5s, proceeding anyway",
                GIT_DAEMON_PORT,
            )

        logger.info(
            "[GitDaemon] Started on port %d, serving %s (pid %d)",
            GIT_DAEMON_PORT, repos_dir, self._git_daemon_proc.pid,
        )

    def _install_repo_access_hook(self, bare_path: str) -> None:
        """Install a pre-receive hook that checks pusher identity.

        Checks the committer email of incoming commits against an
        allowed_agents file.  This is a best-effort guard — the
        authoritative enforcement is in ensure_all_pushed.
        """
        hooks_dir = os.path.join(bare_path, "hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-receive")
        allowed_file = os.path.join(bare_path, "allowed_agents")
        with open(hook_path, "w") as f:
            f.write(
                "#!/bin/sh\n"
                f'ALLOWED="{allowed_file}"\n'
                '[ ! -f "$ALLOWED" ] && exit 0\n'
                "# Check each pushed commit's committer\n"
                'while read old new ref; do\n'
                '  [ "$new" = "0000000000000000000000000000000000000000" ] '
                "&& continue\n"
                '  if [ "$old" = "0000000000000000000000000000000000000000" ]'
                "; then\n"
                '    COMMITS=$(git rev-list "$new")\n'
                "  else\n"
                '    COMMITS=$(git rev-list "$old..$new")\n'
                "  fi\n"
                '  for commit in $COMMITS; do\n'
                '    EMAIL=$(git log -1 --format="%ce" "$commit")\n'
                '    AGENT=$(echo "$EMAIL" | sed -E "s/@.*$//" '
                "| tr '[:upper:]' '[:lower:]')\n"
                '    if ! grep -qFi "$AGENT" "$ALLOWED" 2>/dev/null; then\n'
                '      echo "REJECTED: $AGENT not authorized for this repo"\n'
                '      echo "Allowed: $(cat $ALLOWED 2>/dev/null)"\n'
                "      exit 1\n"
                "    fi\n"
                "  done\n"
                "done\n"
                "exit 0\n"
            )
        os.chmod(hook_path, 0o755)

    def _update_repo_access(
        self, repo_name: str, agent_id: str,
    ) -> None:
        """Add an agent to a repo's allowed_agents list."""
        bare = self._delivery_repos.get(repo_name)
        if not bare:
            return
        allowed_file = os.path.join(bare, "allowed_agents")
        existing: set[str] = set()
        if os.path.isfile(allowed_file):
            with open(allowed_file) as f:
                existing = {
                    line.strip() for line in f if line.strip()
                }
        agent_id_lower = agent_id.lower()
        if agent_id_lower not in existing:
            existing.add(agent_id_lower)
            with open(allowed_file, "w") as f:
                f.write("\n".join(sorted(existing)) + "\n")

    def grant_repo_access(
        self, repo_name: str, agent_id: str,
    ) -> bool:
        """Public wrapper: add ``agent_id`` to the repo's
        ``allowed_agents`` list so its push won't be rejected by the
        pre-receive hook.

        Used by v109 R5.5 cowrite sync to grant push permission when
        a revised plan reassigns files across agents post-clone.

        Returns ``True`` when the grant was applied, ``False`` if
        ``repo_name`` is not in ``self._delivery_repos`` (unknown
        repo — caller should skip logging a success).
        """
        if repo_name not in self._delivery_repos:
            return False
        self._update_repo_access(repo_name, agent_id)
        return True

    def create_agent_clone(
        self,
        agent_id: str,
        role: str,
        repos: list[str] | None = None,
        template: str = "",
    ) -> str:
        """Clone delivery repo(s) for an agent.

        For single-repo projects, clones directly into the agent directory.
        For multi-repo projects, clones each repo into a subdirectory.

        Sets a unique git identity (user.name = role) so that
        ``git blame`` can attribute changes to the correct agent.

        Injects ``.claude/commands/deliver.md`` and ``CLAUDE.md``
        with push/pull workflow instructions.

        Args:
            agent_id (``str``):
                Unique agent identifier.
            role (``str``):
                Agent role name (used for git identity and blame).
            repos (``list[str] | None``):
                Names of delivery repos to clone. Defaults to all repos
                if only one exists, or must be specified for multi-repo.

        Returns:
            ``str``:
                Absolute path to the agent's working directory root.
        """
        if not self._delivery_repos:
            raise RuntimeError(
                "No delivery repos initialised. "
                "Call init_delivery_repo() first."
            )

        # Determine which repos this agent gets
        if repos is None:
            repo_names = list(self._delivery_repos.keys())
        else:
            repo_names = repos

        agent_root = os.path.join(self.worktree_base, f"agent-{agent_id}")

        # Reuse existing clone if it has commits (continuous roundtable)
        if os.path.isdir(os.path.join(agent_root, ".git")):
            try:
                result = subprocess.run(
                    ["git", "rev-list", "--count", "HEAD"],
                    capture_output=True, text=True, timeout=10,
                    cwd=agent_root,
                )
                commit_count = int(result.stdout.strip()) if result.returncode == 0 else 0
                if commit_count > 1:  # >1 means agent has pushed work
                    self._setup_clone_identity(agent_root, agent_id, role)
                    self._clones[agent_id] = agent_root
                    logger.info(
                        "Reusing existing clone for %s (%s): %s (%d commits)",
                        agent_id, role, agent_root, commit_count,
                    )
                    return agent_root
            except Exception:
                pass  # fall through to fresh clone

        # Clean up stale directory (no valid git or no commits)
        if os.path.exists(agent_root):
            shutil.rmtree(agent_root, ignore_errors=True)

        is_single = len(self._delivery_repos) == 1

        if is_single:
            # Single repo: clone directly into agent root
            bare = self._delivery_repos[repo_names[0]]
            subprocess.run(
                ["git", "clone", bare, agent_root],
                capture_output=True, text=True, check=True, timeout=60,
            )
            self._setup_clone_identity(agent_root, agent_id, role)
            self._inject_claude_commands(agent_root, role, agent_id, template)
        else:
            # Multi repo: each repo in a subdirectory
            os.makedirs(agent_root, exist_ok=True)
            for rname in repo_names:
                bare = self._delivery_repos.get(rname)
                if not bare:
                    logger.warning(
                        "Repo '%s' not found for agent %s", rname, agent_id,
                    )
                    continue
                sub = os.path.join(agent_root, rname)
                subprocess.run(
                    ["git", "clone", bare, sub],
                    capture_output=True, text=True, check=True, timeout=60,
                )
                self._setup_clone_identity(sub, agent_id, role)
            # CLAUDE.md at agent root (above repo dirs)
            self._inject_claude_commands(agent_root, role, agent_id, template)

        self._clones[agent_id] = agent_root
        self._agent_repos[agent_id] = repo_names

        # Register this agent in each repo's access control list
        for rname in repo_names:
            self._update_repo_access(rname, agent_id)

        # Symlink shared contracts into clone for easy agent access
        self._link_shared_contracts(agent_root)

        # In sidecar mode, rewrite git remote from local bare-repo path
        # to git://localhost:9418/ so agents push/pull over the network
        # instead of needing a local repos-vol mount.
        if os.environ.get("AGENT_SIDECAR_MODE"):
            self._rewrite_remote_to_daemon(agent_root, repo_names)

        logger.info(
            "Created clone for %s (%s): %s (repos: %s)",
            agent_id, role, agent_root, repo_names,
        )
        return agent_root

    def _setup_clone_identity(
        self, clone_path: str, agent_id: str, role: str,
    ) -> None:
        """Set git user identity and install guardrail hooks."""
        self._run_git(
            "config", "user.name", role, cwd=clone_path,
        )
        self._run_git(
            "config", "user.email", f"{agent_id}@hivecore", cwd=clone_path,
        )
        # Install pre-push hook: reject pushes to any branch other
        # than main.  This forces agents to resolve conflicts on main
        # instead of creating feature branches to bypass them.
        hooks_dir = os.path.join(clone_path, ".git", "hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-push")
        with open(hook_path, "w") as f:
            f.write(
                "#!/bin/sh\n"
                '# Reject push to any branch other than main\n'
                'while read local_ref local_sha remote_ref remote_sha; do\n'
                '  branch=$(echo "$remote_ref" | sed "s|refs/heads/||")\n'
                '  if [ "$branch" != "main" ]; then\n'
                '    echo "ERROR: Push to branch \'$branch\' rejected."\n'
                '    echo "Only push to main. Resolve conflicts instead '\
                'of creating new branches."\n'
                '    exit 1\n'
                '  fi\n'
                'done\n'
                'exit 0\n'
            )
        os.chmod(hook_path, 0o755)

    def _rewrite_remote_to_daemon(
        self, agent_root: str, repo_names: list[str],
    ) -> None:
        """Rewrite git remote URLs to use ``git://localhost:9418/``.

        Called in sidecar mode so agent containers access bare repos
        over the network (via git daemon on the orchestrator) instead
        of requiring a local repos-vol filesystem mount.

        Args:
            agent_root: Path to the agent's working directory root.
            repo_names: List of repo names cloned for this agent.
        """
        is_single = len(self._delivery_repos) == 1

        if is_single:
            # Single repo cloned directly into agent_root
            dirs = [agent_root]
        else:
            dirs = [
                os.path.join(agent_root, rname)
                for rname in repo_names
            ]

        for repo_dir in dirs:
            git_dir = os.path.join(repo_dir, ".git")
            if not os.path.isdir(git_dir):
                continue

            # Determine which bare repo name this clone maps to
            rname = None
            for name, bare_path in self._delivery_repos.items():
                result = subprocess.run(
                    ["git", "remote", "get-url", "origin"],
                    cwd=repo_dir,
                    capture_output=True, text=True, timeout=10,
                )
                if result.returncode == 0 and bare_path in result.stdout.strip():
                    rname = name
                    break
            if rname is None and len(self._delivery_repos) == 1:
                rname = next(iter(self._delivery_repos))
            if rname is None:
                continue

            daemon_url = f"git://localhost:{GIT_DAEMON_PORT}/{rname}.git"
            subprocess.run(
                ["git", "remote", "set-url", "origin", daemon_url],
                cwd=repo_dir,
                capture_output=True, text=True, timeout=10,
            )
            logger.info(
                "[GitRemote] %s → %s", repo_dir, daemon_url,
            )

    def iter_repo_dirs(self, root_dir: str) -> list[str]:
        """Return actual git repo directories within *root_dir*.

        In single-repo mode the root itself is the repo.  In multi-repo
        mode each delivery repo lives in a subdirectory named after the
        repo (e.g. ``root_dir/frontend/``, ``root_dir/backend/``).

        Sub-directories are checked first so that an accidental
        ``git init`` at the root level does not mask real sub-repos.

        Args:
            root_dir (``str``):
                Parent directory (delivery dir or agent clone root).

        Returns:
            ``list[str]``:
                List of directories that contain a ``.git`` folder.
        """
        # Multi-repo: check sub-directories first
        if len(self._delivery_repos) > 1:
            result = []
            for name in self._delivery_repos:
                sub = os.path.join(root_dir, name)
                if os.path.isdir(os.path.join(sub, ".git")):
                    result.append(sub)
            if result:
                return result
        # Single-repo or no sub-repos matched
        if os.path.isdir(os.path.join(root_dir, ".git")):
            return [root_dir]
        return []

    def ensure_all_pushed(self) -> None:
        """Push unpushed agent commits to their bare repos.

        For each agent clone, checks every sub-repo for local commits
        that haven't been pushed to the bare repo.  If found, executes
        ``git push`` (with rebase retry on failure).

        This keeps the bare repos as the single source of truth so that
        ``clone_for_acceptance`` always produces complete code without
        needing post-merge fallbacks.
        """
        logger.info(
            "[EnsurePush] Start: %d clones, delivery_repos=%s",
            len(self._clones),
            list(self._delivery_repos.keys()),
        )
        if not self._clones:
            logger.info("[EnsurePush] No clones, skipping")
            return

        pushed = 0
        for agent_id, clone_root in self._clones.items():
            # Only push repos that this agent was assigned to.
            # Agents can clone/modify any repo in their workspace,
            # but we only propagate changes to their designated repos
            # to prevent cross-repo contamination.
            allowed_repos = set(self._agent_repos.get(agent_id, []))

            for repo_dir in self.iter_repo_dirs(clone_root):
                repo_name = os.path.basename(repo_dir)
                # Single-repo mode: clone root IS the repo, its
                # basename won't match the logical name ("main").
                # Skip the check — no cross-repo risk with one repo.
                is_single_repo = len(self._delivery_repos) <= 1
                if (
                    not is_single_repo
                    and allowed_repos
                    and repo_name not in allowed_repos
                ):
                    logger.info(
                        "[EnsurePush] %s/%s skipped (not in "
                        "agent's assigned repos: %s)",
                        agent_id[:12], repo_name,
                        list(allowed_repos),
                    )
                    continue

                try:
                    # Check if there are local commits at all
                    has_commits = subprocess.run(
                        ["git", "rev-parse", "HEAD"],
                        cwd=repo_dir,
                        capture_output=True, text=True, timeout=10,
                    )
                    if has_commits.returncode != 0:
                        continue  # no commits at all

                    # Check if origin/main exists (first push case)
                    has_remote = subprocess.run(
                        ["git", "rev-parse", "origin/main"],
                        cwd=repo_dir,
                        capture_output=True, text=True, timeout=10,
                    )
                    if has_remote.returncode != 0:
                        # origin/main doesn't exist = never pushed
                        unpushed = "first push"
                    else:
                        result = subprocess.run(
                            ["git", "log", "origin/main..HEAD",
                             "--oneline"],
                            cwd=repo_dir,
                            capture_output=True, text=True, timeout=10,
                        )
                        unpushed = result.stdout.strip()

                    if not unpushed:
                        continue  # already pushed

                    repo_name = os.path.basename(repo_dir)

                    # Fix remote URL if it doesn't point to a known
                    # bare repo.  Agents sometimes set origin to wrong
                    # paths (e.g. /workspace/shared/repo.git).
                    self._fix_remote_url(repo_dir, repo_name)

                    logger.info(
                        "[EnsurePush] %s/%s has unpushed commits, "
                        "pushing...",
                        agent_id[:12], repo_name,
                    )

                    # Attempt push
                    for attempt in range(3):
                        push = subprocess.run(
                            ["git", "push", "origin", "main"],
                            cwd=repo_dir,
                            capture_output=True, text=True, timeout=30,
                        )
                        if push.returncode == 0:
                            pushed += 1
                            logger.info(
                                "[EnsurePush] %s/%s pushed OK",
                                agent_id[:12], repo_name,
                            )
                            break

                        # Non-fast-forward → rebase and retry
                        push_err = push.stderr.strip()[:200]
                        logger.info(
                            "[EnsurePush] %s/%s push failed "
                            "(attempt %d/3): %s",
                            agent_id[:12], repo_name,
                            attempt + 1, push_err,
                        )
                        rebase = subprocess.run(
                            ["git", "pull", "--rebase",
                             "origin", "main"],
                            cwd=repo_dir,
                            capture_output=True, text=True, timeout=30,
                        )
                        if rebase.returncode != 0:
                            # Rebase conflict — abort rebase first
                            subprocess.run(
                                ["git", "rebase", "--abort"],
                                cwd=repo_dir,
                                capture_output=True, timeout=10,
                            )
                            # Merge with -X ours: auto-resolve all
                            # conflicts in favour of THIS agent's
                            # version.  Guarantees the merge always
                            # succeeds (no leftover MERGING state).
                            merge = subprocess.run(
                                ["git", "pull", "--no-rebase",
                                 "--no-edit", "-X", "ours",
                                 "origin", "main",
                                 "--allow-unrelated-histories"],
                                cwd=repo_dir,
                                capture_output=True, text=True,
                                timeout=30,
                            )
                            if merge.returncode != 0:
                                # Even -X ours failed (e.g. unrelated
                                # histories edge case).  Abort merge
                                # to clean up MERGING state so next
                                # attempt starts fresh.
                                subprocess.run(
                                    ["git", "merge", "--abort"],
                                    cwd=repo_dir,
                                    capture_output=True, timeout=10,
                                )
                                logger.warning(
                                    "[EnsurePush] %s/%s merge -X ours "
                                    "failed: %s",
                                    agent_id[:12], repo_name,
                                    merge.stderr.strip()[:200],
                                )
                    else:
                        logger.warning(
                            "[EnsurePush] %s/%s failed after 3 "
                            "attempts",
                            agent_id[:12], repo_name,
                        )
                except Exception as exc:
                    logger.warning(
                        "[EnsurePush] %s error: %s",
                        agent_id[:12], exc,
                    )

        if pushed:
            logger.info(
                "[EnsurePush] Pushed %d repo(s) from %d agent(s)",
                pushed, len(self._clones),
            )

    def _fix_remote_url(self, repo_dir: str, repo_name: str) -> None:
        """Ensure origin remote points to the correct bare repo.

        Agents sometimes set ``origin`` to wrong paths (e.g.
        ``/workspace/shared/repo.git`` instead of
        ``/workspace/repos/frontend.git``).  This method detects and
        corrects the URL before push.

        Args:
            repo_dir: Path to the agent's git working directory.
            repo_name: Directory basename (used to match bare repo name).
        """
        if not self._delivery_repos:
            return

        # Read current origin URL
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_dir,
            capture_output=True, text=True, timeout=10,
        )
        has_origin = result.returncode == 0
        current_url = result.stdout.strip() if has_origin else ""

        # Check if it already points to a known local bare repo path.
        # NOTE: git daemon URLs (git://localhost:9418/) are NOT skipped
        # here because _fix_remote_url runs on the orchestrator side
        # (ensure_all_pushed).  The orchestrator has local filesystem
        # access to bare repos and should use local paths for reliability
        # (avoids depending on git daemon being alive at shutdown time).
        if has_origin:
            known_paths = set(self._delivery_repos.values())
            if current_url in known_paths:
                return  # already correct (local path)

        # Try to find the correct bare repo by matching repo_name
        # against delivery repo names (e.g. "frontend" -> frontend.git)
        correct_path = None
        for name, bare_path in self._delivery_repos.items():
            if name == repo_name or repo_name.startswith(name):
                correct_path = bare_path
                break

        # Fallback: use agent→repo mapping from create_agent_clone.
        # When Agent git-init at root, repo_name is "agent-Agent-xxx"
        # which won't match. Use _agent_repos to find the right repo.
        if not correct_path:
            for aid, repos in self._agent_repos.items():
                if aid in repo_dir:
                    if len(repos) == 1:
                        correct_path = self._delivery_repos.get(repos[0])
                    break

        if not correct_path and len(self._delivery_repos) == 1:
            correct_path = next(iter(self._delivery_repos.values()))

        if not correct_path and self.delivery_repo:
            correct_path = self.delivery_repo

        if not correct_path:
            return

        if has_origin and correct_path != current_url:
            subprocess.run(
                ["git", "remote", "set-url", "origin", correct_path],
                cwd=repo_dir,
                capture_output=True, text=True, timeout=10,
            )
            logger.info(
                "[EnsurePush] Fixed remote URL: %s -> %s",
                current_url, correct_path,
            )
        elif not has_origin:
            subprocess.run(
                ["git", "remote", "add", "origin", correct_path],
                cwd=repo_dir,
                capture_output=True, text=True, timeout=10,
            )
            logger.info(
                "[EnsurePush] Added missing origin: %s",
                correct_path,
            )

    @staticmethod
    def _link_shared_contracts(target_dir: str) -> None:
        """Symlink shared contracts into an agent working directory.

        Creates ``.hivecore/contracts/`` in *target_dir* with symlinks
        pointing back to ``/workspace/shared/contracts/``, so agents can
        read the team-consensus API contracts without leaving their own
        working tree.
        """
        shared_contracts = "/workspace/shared/contracts"
        if not os.path.isdir(shared_contracts):
            return

        dst_dir = os.path.join(target_dir, ".hivecore", "contracts")
        os.makedirs(dst_dir, exist_ok=True)

        for fname in os.listdir(shared_contracts):
            src = os.path.join(shared_contracts, fname)
            dst = os.path.join(dst_dir, fname)
            if os.path.isfile(src) and not os.path.exists(dst):
                try:
                    os.symlink(src, dst)
                except OSError:
                    # Fallback: copy if symlinks not supported
                    shutil.copy2(src, dst)

    def get_clone_path(self, agent_id: str) -> str | None:
        """Get the clone directory for an agent.

        Args:
            agent_id (``str``):
                Agent identifier.

        Returns:
            ``str | None``:
                Clone path, or None if not created.
        """
        return self._clones.get(agent_id)

    def clone_for_acceptance(self, target_dir: str) -> str:
        """Clone all delivery repos for acceptance testing.

        Single-repo: clones directly into ``target_dir``.
        Multi-repo: clones each repo into ``target_dir/{name}/``.

        Args:
            target_dir (``str``):
                Directory to clone into.

        Returns:
            ``str``:
                Path to the acceptance root directory.
        """
        if not self._delivery_repos:
            raise RuntimeError("No delivery repos initialised.")

        if os.path.exists(target_dir):
            shutil.rmtree(target_dir, ignore_errors=True)
            # Force-remove if rmtree failed (e.g. locked files from npm)
            if os.path.exists(target_dir):
                logger.warning(
                    "rmtree failed for %s, retrying with subprocess",
                    target_dir,
                )
                subprocess.run(
                    ["rm", "-rf", target_dir],
                    capture_output=True, timeout=30,
                )

        is_single = len(self._delivery_repos) == 1

        if is_single:
            name, bare = next(iter(self._delivery_repos.items()))
            result = subprocess.run(
                ["git", "clone", bare, target_dir],
                capture_output=True, text=True, timeout=60,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"git clone failed (rc={result.returncode}): "
                    f"{result.stderr.strip()}"
                )
        else:
            os.makedirs(target_dir, exist_ok=True)
            for name, bare in self._delivery_repos.items():
                sub = os.path.join(target_dir, name)
                result = subprocess.run(
                    ["git", "clone", bare, sub],
                    capture_output=True, text=True, timeout=60,
                )
                if result.returncode != 0:
                    raise RuntimeError(
                        f"git clone '{name}' failed (rc={result.returncode}): "
                        f"{result.stderr.strip()}"
                    )

        logger.info(
            "Cloned %d delivery repo(s) for acceptance: %s",
            len(self._delivery_repos), target_dir,
        )
        return target_dir

    def distribute_scaffold_to_repos(
        self, scaffold_clone: str,
    ) -> dict[str, list[str]] | None:
        """Read scaffold manifest and split into multiple delivery repos.

        After scaffold finishes, checks for ``.hivecore/repos.json``.
        If present, creates separate delivery repos from scaffold's
        directory structure.

        Manifest format::

            [
              {"name": "frontend", "path": "frontend", "agents": ["frontend"]},
              {"name": "backend",  "path": "backend",  "agents": ["backend"]}
            ]

        ``agents`` lists the *roles* (not agent_ids) that should push
        to this repo.

        Args:
            scaffold_clone (``str``):
                Path to scaffold's clone directory.

        Returns:
            ``dict[str, list[str]] | None``:
                Mapping of repo_name → list of role names.
                None if single-repo (no manifest found).
        """
        import json as _json

        # Read scaffold output (from the delivered repo)
        temp = os.path.join(self.worktree_base, "_scaffold-read")
        if os.path.exists(temp):
            shutil.rmtree(temp)

        # Clone the bootstrap repo to inspect scaffold's pushed code
        bootstrap = self._delivery_repos.get("main")
        if not bootstrap:
            return None

        subprocess.run(
            ["git", "clone", bootstrap, temp],
            capture_output=True, text=True, check=True, timeout=60,
        )

        manifest = os.path.join(temp, ".hivecore", "repos.json")
        if not os.path.isfile(manifest):
            shutil.rmtree(temp, ignore_errors=True)
            return None  # single repo — no split needed

        with open(manifest, encoding="utf-8") as f:
            repos_config = _json.load(f)

        agent_map: dict[str, list[str]] = {}
        for repo_def in repos_config:
            name = repo_def["name"]
            path = repo_def.get("path", name)
            agents = repo_def.get("agents", [])
            agent_map[name] = agents

            # Create the delivery repo
            bare = self.init_delivery_repo(name)

            # Clone it, copy scaffold files, push
            init_clone = os.path.join(self.worktree_base, f"_init-{name}")
            if os.path.exists(init_clone):
                shutil.rmtree(init_clone)
            subprocess.run(
                ["git", "clone", bare, init_clone],
                capture_output=True, text=True, check=True, timeout=60,
            )
            self._setup_clone_identity(init_clone, "scaffold", "scaffold")

            # Copy relevant files from scaffold's subdirectory
            src = os.path.join(temp, path)
            if os.path.isdir(src):
                for item in os.listdir(src):
                    s = os.path.join(src, item)
                    d = os.path.join(init_clone, item)
                    if os.path.isdir(s):
                        shutil.copytree(s, d, dirs_exist_ok=True)
                    else:
                        shutil.copy2(s, d)

            # Also copy root-level shared config files (.gitignore, etc.)
            for shared_file in (".gitignore", ".editorconfig"):
                sf = os.path.join(temp, shared_file)
                if os.path.isfile(sf):
                    shutil.copy2(sf, os.path.join(init_clone, shared_file))

            self._run_git("add", "-A", cwd=init_clone)
            self._run_git(
                "commit", "-m", f"[scaffold] {name} initial structure",
                "--allow-empty", check=False, cwd=init_clone,
            )
            self._run_git(
                "push", "-u", "origin", "HEAD:main", cwd=init_clone,
            )
            shutil.rmtree(init_clone, ignore_errors=True)

        # Remove the bootstrap "main" repo (code is now distributed)
        old_main = self._delivery_repos.pop("main", None)
        if old_main and os.path.exists(old_main):
            shutil.rmtree(old_main)
        if self._delivery_repos:
            self.delivery_repo = next(iter(self._delivery_repos.values()))

        shutil.rmtree(temp, ignore_errors=True)

        logger.info(
            "Distributed scaffold to %d repos: %s",
            len(agent_map), list(agent_map.keys()),
        )
        return agent_map

    # ------------------------------------------------------------------
    # Claude Code configuration injection
    # ------------------------------------------------------------------

    def _inject_claude_commands(
        self, clone_path: str, role: str,
        agent_id: str = "",
        template: str = "",
    ) -> None:
        """Write CLAUDE.md and .claude/skills/ into a clone.

        Injects three skills (setup, verify, deliver) that constrain
        agent behaviour at each phase of its lifecycle.

        Args:
            clone_path (``str``):
                Root of the agent's working directory.
            role (``str``):
                Agent role name.
            agent_id (``str``):
                Agent identifier (for repo access list).
            template (``str``):
                Agent template name (e.g. ``"code-frontend"``,
                ``"design"``).  If provided, uses the template's
                CLAUDE.md instead of the generic one.
        """
        # Choose CLAUDE.md content based on template
        claude_content = _resolve_claude_md(
            template=template,
            role=role,
            project_id=getattr(self, "_project_id", None),
        )

        # Multi-repo: inject repo directory layout so Agent knows
        # where to cd and that it must NOT git init at root.
        if len(self._delivery_repos) > 1:
            my_repos = set(self._agent_repos.get(agent_id, []))
            repo_lines = []
            for name in self._delivery_repos:
                if name in my_repos:
                    repo_lines.append(f"- ✅ `{name}/` — **你的仓库**")
                else:
                    repo_lines.append(f"- ❌ `{name}/` — 其他 Agent 负责")
            layout_section = (
                "\n## ⚠️ 仓库权限（最高优先级）\n\n"
                "这是一个**多仓库**项目。你只能修改分配给你的仓库：\n\n"
                + "\n".join(repo_lines)
                + "\n\n### 必须遵守\n\n"
                "1. **只在 ✅ 标记的仓库中编码和提交**\n"
                "2. **绝对禁止**修改 ❌ 标记的仓库中的任何文件\n"
                "3. 如果任务需要其他仓库的配合，通过 "
                "`/workspace/shared/contracts/` 定义 API 契约，"
                "让对应 Agent 去实现\n"
                "4. **绝对禁止**在根目录执行 git 命令"
                "（根目录不是 git 仓库）\n"
                "5. **绝对禁止** `git clone` 其他仓库到你的工作目录\n"
            )
            claude_content += layout_section

        # Ensure .gitignore excludes agent config files
        gitignore_path = os.path.join(clone_path, ".gitignore")
        ignore_entries = {"CLAUDE.md", ".claude/"}
        existing: set[str] = set()
        if os.path.isfile(gitignore_path):
            with open(gitignore_path, encoding="utf-8") as f:
                existing = {line.strip() for line in f if line.strip()}
        missing = ignore_entries - existing
        if missing:
            with open(gitignore_path, "a", encoding="utf-8") as f:
                for entry in sorted(missing):
                    f.write(f"{entry}\n")

        # CLAUDE.md at working directory root (auto-loaded by Claude Code)
        claude_md = os.path.join(clone_path, "CLAUDE.md")
        with open(claude_md, "w", encoding="utf-8") as f:
            f.write(claude_content)

        # peer-comm push: wire hooks via .claude/settings.local.json.
        # Use `template` (canonical role enum like "code-backend") instead
        # of `role` (stripped lowercased agent_id like "agent-335-2-6cda2e")
        # so shared-readonly-guard's `if [ "$ROLE" = "code-backend" ]` check
        # matches. Fall back to `role` for legacy paths where template is
        # empty (but read-only guard then defaults to deny-for-all).
        if os.environ.get("HIVECORE_PEER_PUSH", "1") != "0":
            try:
                settings_dir = os.path.join(clone_path, ".claude")
                os.makedirs(settings_dir, exist_ok=True)
                settings = _build_peer_comm_settings(
                    agent_id=agent_id,
                    agent_role=template or role,
                )
                settings_path = os.path.join(
                    settings_dir, "settings.local.json",
                )
                with open(settings_path, "w", encoding="utf-8") as _f:
                    json.dump(settings, _f, indent=2, ensure_ascii=False)
                logger.debug(
                    "[peer-comm] wrote %s (agent_id=%s role=%s)",
                    settings_path, agent_id, role,
                )
            except Exception as _exc:
                logger.warning(
                    "[peer-comm] failed to write settings.local.json: %s",
                    _exc,
                )

        # .claude/skills/ — lifecycle skills injected per role
        all_skills = {
            "setup": _SKILL_SETUP,
            "verify": _SKILL_VERIFY,
            "deliver": _SKILL_DELIVER,
            "fix": _SKILL_FIX,
            "env-fix": _SKILL_ENV_FIX,
            "restart-service": _SKILL_RESTART_SERVICE,
            "scaffold": _SKILL_SCAFFOLD,
        }

        # Role-based skill selection
        if role in ("scaffold", "architect", "planner"):
            # Scaffold agents: only scaffold + setup + deliver
            selected = ("setup", "scaffold", "deliver")
        else:
            # Work agents: full lifecycle + restart-service
            selected = (
                "setup", "verify", "deliver", "fix",
                "env-fix", "restart-service",
            )

        for skill_name in selected:
            content = all_skills[skill_name]
            skill_dir = os.path.join(
                clone_path, ".claude", "skills", skill_name,
            )
            os.makedirs(skill_dir, exist_ok=True)
            skill_md = os.path.join(skill_dir, "SKILL.md")
            with open(skill_md, "w", encoding="utf-8") as f:
                f.write(content)

    def list_files(self, directory: str) -> list[dict[str, str | int]]:
        """List deliverable files in a directory, respecting .gitignore.

        Uses ``git ls-files`` so that node_modules, __pycache__, build
        artifacts and other ignored paths are automatically excluded.
        Falls back to os.walk (skipping .git) if git is unavailable.

        Args:
            directory (``str``):
                Root directory to walk (must be inside a git repo).

        Returns:
            ``list[dict]``:
                List of dicts with 'path' and 'size' keys.
        """
        files: list[dict[str, str | int]] = []

        # Acceptance-process artifacts that land inside the delivery
        # clone (validators run with cwd=repo_dir) but are NOT part of
        # the deliverable. ``git ls-files --others`` picks them up
        # because the project's .gitignore doesn't know about them.
        _PROCESS_DIRS = (".playwright-mcp", ".ux-shots")

        def _is_process_artifact(rel_path: str) -> bool:
            top = rel_path.replace("\\", "/").split("/", 1)[0]
            return top in _PROCESS_DIRS

        # Prefer git ls-files: only tracked + untracked-but-not-ignored
        try:
            result = subprocess.run(
                ["git", "ls-files", "--cached", "--others",
                 "--exclude-standard"],
                cwd=directory,
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0 and result.stdout.strip():
                for rel in result.stdout.strip().split("\n"):
                    rel = rel.strip()
                    if not rel or _is_process_artifact(rel):
                        continue
                    full = os.path.join(directory, rel)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        size = 0
                    files.append({"path": rel, "size": size})
                logger.info(
                    "list_files via git: %d files (gitignore respected)",
                    len(files),
                )
                return files
        except Exception as exc:
            logger.debug("git ls-files failed, falling back to walk: %s", exc)

        # Fallback: os.walk skipping .git
        for root, dirs, filenames in os.walk(directory):
            dirs[:] = [
                d for d in dirs
                if d != ".git" and d not in _PROCESS_DIRS
            ]
            for fname in filenames:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, directory)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                files.append({"path": rel, "size": size})
        return files

    def cleanup_clones(self) -> None:
        """Remove all agent clones (keeps delivery repos for next round)."""
        for agent_id, clone_path in list(self._clones.items()):
            if os.path.exists(clone_path):
                shutil.rmtree(clone_path, ignore_errors=True)
        self._clones.clear()
        logger.info("Agent clone cleanup complete")

    def cleanup_delivery_repos(self) -> None:
        """Remove the delivery clone but keep bare repos.

        The bare repos in ``repos/`` contain agent commits from
        previous rounds and must be preserved so that Round N+1 can
        re-clone and re-merge without losing code.  Only the delivery
        checkout (used by acceptance) is deleted.
        """
        # Only remove the delivery clone, not the bare repos
        delivery = os.path.join(self.worktree_base, "delivery")
        if os.path.exists(delivery):
            shutil.rmtree(delivery, ignore_errors=True)
        self.delivery_repo = ""
        # Keep self._delivery_repos intact — bare repos still on disk
        logger.info("Delivery repos cleanup complete")

    # ------------------------------------------------------------------
    # Worktree management (legacy)
    # ------------------------------------------------------------------

    def create_worktree(self, agent_id: str) -> str:
        """Create a git worktree for an agent on a new branch.

        The branch is created from the current HEAD of main, so it
        includes any files committed by the scaffold agent.

        Args:
            agent_id: Unique identifier for the agent (e.g. "backend").

        Returns:
            Absolute path to the worktree directory.

        Raises:
            RuntimeError: If worktree creation fails.
        """
        branch = f"agent/{agent_id}"
        wt_path = os.path.join(self.worktree_base, f"wt-{agent_id}")

        # Clean up stale worktree if it exists
        if os.path.exists(wt_path):
            self._remove_worktree(wt_path)

        # Remove stale branch if it exists
        self._run_git("branch", "-D", branch, check=False)

        # Create worktree with new branch from HEAD
        self._run_git("worktree", "add", "-b", branch, wt_path)

        self._worktrees[agent_id] = wt_path
        self._branches[agent_id] = branch

        # Symlink shared contracts into worktree for easy agent access
        self._link_shared_contracts(wt_path)

        logger.info(
            "Created worktree for %s: %s (branch: %s)",
            agent_id, wt_path, branch,
        )
        return wt_path

    def get_worktree_path(self, agent_id: str) -> str | None:
        """Get the worktree path for an agent.

        Args:
            agent_id: Agent identifier.

        Returns:
            Worktree path, or None if not created.
        """
        return self._worktrees.get(agent_id)

    # ------------------------------------------------------------------
    # Merging
    # ------------------------------------------------------------------

    def get_branches(self) -> list[str]:
        """Return all agent branch names."""
        return list(self._branches.values())

    def get_agent_for_branch(self, branch: str) -> str:
        """Find the agent_id that owns a branch."""
        for aid, b in self._branches.items():
            if b == branch:
                return aid
        return branch.replace("agent/", "")

    def checkout_main(self) -> None:
        """Ensure HEAD is on the main branch."""
        self._run_git("checkout", "main")

    def merge_all(self) -> MergeResult:
        """Merge all agent branches into main.

        Attempts octopus merge first (all branches at once). If that
        fails, falls back to sequential merges. Conflicts are NOT
        auto-resolved here — the caller (ContainerOrchestrator) handles
        conflict resolution via the Merge Agent.

        Returns:
            MergeResult with details of the merge outcome.
        """
        result = MergeResult()
        branches = list(self._branches.values())

        if not branches:
            logger.warning("No agent branches to merge")
            result.success = True
            return result

        self.checkout_main()

        # Try octopus merge (all at once)
        if len(branches) == 1:
            ret = self._run_git(
                "merge", branches[0],
                "-m", "Merge agent branch",
                check=False,
            )
        else:
            ret = self._run_git(
                "merge", *branches,
                "-m", "Octopus merge: all agent branches",
                check=False,
            )

        if ret.returncode == 0:
            result.success = True
            result.merged_branches = branches
            result.merge_log = ret.stdout
            logger.info(
                "Octopus merge succeeded: %d branches", len(branches)
            )
            return result

        # Octopus failed — abort (caller will handle sequential)
        logger.warning(
            "Octopus merge failed, falling back to sequential merge"
        )
        self.abort_merge()
        return result

    def merge_branch(self, branch: str) -> tuple[bool, list[str]]:
        """Merge a single branch into the current HEAD (main).

        Does NOT auto-resolve conflicts. If conflicts occur, the
        working tree is left in "merging" state for the caller to
        resolve (via Merge Agent or agent fix).

        Args:
            branch: Branch name to merge.

        Returns:
            Tuple of (success, conflict_files).
        """
        ret = self._run_git(
            "merge", branch,
            "-m", f"Merge {branch}",
            check=False,
        )
        if ret.returncode == 0:
            return True, []

        conflicts = self._get_conflict_files()
        logger.info(
            "Merge conflict: %s → %d files", branch, len(conflicts)
        )
        return False, conflicts

    def get_conflict_details(self, branch: str) -> ConflictInfo:
        """Get detailed conflict information including file contents.

        Must be called while the repo is in a merge-conflict state
        (after a failed ``merge_branch`` call, before ``abort_merge``).

        Args:
            branch: The branch being merged.

        Returns:
            ConflictInfo with file paths and contents with markers.
        """
        files = self._get_conflict_files()
        file_contents: dict[str, str] = {}
        for fpath in files:
            full = os.path.join(self.repo_dir, fpath)
            try:
                with open(full, encoding="utf-8", errors="replace") as f:
                    file_contents[fpath] = f.read()
            except OSError:
                pass

        return ConflictInfo(
            branch=branch,
            agent_id=self.get_agent_for_branch(branch),
            files=files,
            file_contents=file_contents,
        )

    def has_unresolved_conflicts(self) -> bool:
        """Check if any files still have unresolved conflict markers."""
        conflicts = self._get_conflict_files()
        return len(conflicts) > 0

    def stage_and_commit_merge(self, message: str = "") -> bool:
        """Stage all files and commit the current merge resolution.

        Call after the Merge Agent has resolved conflicts.

        Returns:
            True if commit succeeded.
        """
        self._run_git("add", "-A")
        msg = message or "Merge conflict resolved by Merge Agent"
        ret = self._run_git(
            "commit", "--no-edit", "--allow-empty",
            "-m", msg,
            check=False,
        )
        return ret.returncode == 0

    def abort_merge(self) -> None:
        """Abort the current in-progress merge."""
        self._run_git("merge", "--abort", check=False)

    def _get_conflict_files(self) -> list[str]:
        """List files with merge conflicts in the working tree."""
        ret = self._run_git(
            "diff", "--name-only", "--diff-filter=U", check=False
        )
        if ret.returncode != 0:
            return []
        return [f for f in ret.stdout.strip().split("\n") if f]

    # ------------------------------------------------------------------
    # File listing
    # ------------------------------------------------------------------

    def list_merged_files(self) -> list[dict[str, str | int]]:
        """List all files in the merged main branch.

        Returns:
            List of dicts with 'path' and 'size' keys.
        """
        files: list[dict[str, str | int]] = []
        for root, dirs, filenames in os.walk(self.repo_dir):
            # Skip .git and acceptance-process artifact dirs (see
            # list_files: validators run with cwd=repo_dir and drop
            # .playwright-mcp/ etc. there).
            dirs[:] = [
                d for d in dirs
                if d != ".git"
                and d not in (".playwright-mcp", ".ux-shots")
            ]
            for fname in filenames:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, self.repo_dir)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                files.append({"path": rel, "size": size})
        return files

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup(self) -> None:
        """Remove all worktrees and their branches."""
        for agent_id, wt_path in list(self._worktrees.items()):
            self._remove_worktree(wt_path)

        # Prune stale worktree metadata
        self._run_git("worktree", "prune", check=False)

        # Remove agent branches
        for branch in self._branches.values():
            self._run_git("branch", "-D", branch, check=False)

        self._worktrees.clear()
        self._branches.clear()
        logger.info("Workspace cleanup complete")

    def _remove_worktree(self, wt_path: str) -> None:
        """Remove a single worktree directory."""
        self._run_git("worktree", "remove", "--force", wt_path, check=False)
        # Force-remove if git worktree remove didn't clean up
        if os.path.exists(wt_path):
            shutil.rmtree(wt_path, ignore_errors=True)

    # ------------------------------------------------------------------
    # Git helpers
    # ------------------------------------------------------------------

    def _run_git(
        self, *args: str, check: bool = True, cwd: str | None = None,
    ) -> subprocess.CompletedProcess:
        """Run a git command in the repo directory.

        Args:
            *args: Git subcommand and arguments.
            check: If True, raise on non-zero exit.
            cwd: Working directory override (defaults to repo_dir).

        Returns:
            CompletedProcess with stdout/stderr.
        """
        cmd = ["git", *args]
        try:
            return subprocess.run(
                cmd,
                cwd=cwd or self.repo_dir,
                capture_output=True,
                text=True,
                check=check,
                timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            logger.debug(
                "git %s failed (rc=%d): %s",
                args[0], exc.returncode, exc.stderr.strip(),
            )
            raise
        except subprocess.TimeoutExpired:
            logger.error("git %s timed out", args[0])
            raise RuntimeError(f"git {args[0]} timed out after 60s")



# ---------------------------------------------------------------------------
# Skill templates — injected into .claude/skills/<name>/SKILL.md
# ---------------------------------------------------------------------------

_SKILL_SETUP = """\
---
name: setup
description: >
  开工前执行：读取团队 API 契约和项目规范，理解自己的职责范围。
  在 Agent 接到任务后、开始编码前自动触发。
allowed-tools: Read, Bash, Grep, Glob
---

## 开工准备

按以下顺序执行：

### 0. 进入工作目录

**先确认当前目录是否有 `.git`**：

```bash
ls -d .git 2>/dev/null || echo "NOT_A_GIT_REPO"
```

如果输出 `NOT_A_GIT_REPO`，说明你在多仓库项目的根目录。
**必须先 `cd` 到你负责的子目录**（包含 `.git` 的目录）再继续：

```bash
# 列出所有子目录中的 git 仓库
for d in */; do [ -d "$d/.git" ] && echo "$d"; done
```

选择你的角色对应的子目录，`cd` 进去后再执行后续步骤。
**后续所有操作都必须在该子目录中进行。**

### 1. 读取团队共识

```bash
cat /workspace/shared/project_spec.json 2>/dev/null || echo "无项目规范"
```

理解：
- 项目整体架构（repos、技术栈、端口分配）
- 你负责的仓库和模块

### 2. 读取 API 契约

```bash
ls /workspace/shared/contracts/ 2>/dev/null && cat /workspace/shared/contracts/*.json
```

理解：
- 你需要实现的 API 端点（作为 provider）
- 你需要调用的 API 端点（作为 consumer）
- 请求/响应格式

### 3. 读取团队经验

调用 `get_learnings()` MCP 工具，了解之前的踩坑记录。

### 4. 确认 API 依赖

如果你需要调用其他仓库的 API（你是 consumer）：

```bash
# 查看 contracts 中是否有详细 response schema
cat /workspace/shared/contracts/api_spec.json 2>/dev/null
```

如果 contracts 只有 path/method 没有 response 字段格式：
1. 用 `list_peers` 查看队友
2. 用 `ask_peer` 问 provider："GET /api/apps 的返回字段名和类型是什么？"
3. 把确认的格式写入 `/workspace/shared/contracts/` 供双方参考

### 5. 确认工作范围

总结你要做的事情，列出关键文件和端点，然后开始编码。
"""

_SKILL_VERIFY = """\
---
name: verify
description: >
  编码完成后执行：写 startup manifest、安装依赖、构建、启动服务、
  健康检查。验证通过后杀掉服务进程。在 Agent 完成编码后、deliver 前触发。
allowed-tools: Read, Write, Bash, Grep, Glob
---

## 自验证流程

你已完成编码，现在必须验证服务能正常启动。

### Step 1: 写 startup manifest

**重要**：写到 `/workspace/shared/` 目录（共享目录），文件名用你的 agent ID：
`/workspace/shared/startup_{你的agent_id}.json`

如果你不知道自己的 agent ID，用角色名代替（如 `startup_frontend.json`）。
**不要**写 `startup_manifest.json` 到仓库根目录。

```json
{{
  "services": [
    {{
      "name": "服务名（唯一标识，如 user-app）",
      "type": "frontend",
      "slug": "user",
      "label": "用户端",
      "is_primary": true,
      "cwd": ".",
      "install": "安装命令",
      "build": "构建命令（可选）",
      "start": "启动命令",
      "port": 端口号,
      "health": "健康检查路径",
      "description": "用途说明（可选）",
      "credentials": [
        {{
          "role": "测试账号",
          "username": "user",
          "password": "123456",
          "login_url": "/login"
        }}
      ]
    }}
  ]
}}
```

**字段必填（type、slug 不填则验收无法生成公开 URL）**：
- `type`: `"frontend"` 或 `"backend"`（必须小写）
- `slug`: URL 子域名片段，如 `user`/`admin`/`merchant`/`api`。
  小写字母数字和连字符；多前端项目用来区分入口。
- `label`: 中文显示名，如 `"管理后台"`（给验收人看）
- `is_primary`: 仅对 frontend 有效；一个项目只能有一个 primary
  frontend，它会挂在 `p{{round_prefix}}.ones.yisuitec.com/` 根子域名；
  其他 frontend 挂在 `{{slug}}-p{{round_prefix}}.ones.yisuitec.com/`
- `credentials`（可选但强烈推荐）: 如果这个 service 需要登录，
  列出测试账号方便验收人使用。

**多前端示例**（用户端 + 管理后台 + 共享后端 API）：
```json
{{
  "services": [
    {{
      "name": "user-app", "type": "frontend", "slug": "user",
      "label": "用户端", "is_primary": true,
      "port": 3000, "start": "npx vite preview --host 0.0.0.0 --port 3000",
      "health": "/"
    }},
    {{
      "name": "admin-dashboard", "type": "frontend", "slug": "admin",
      "label": "管理后台",
      "port": 3001, "start": "npx vite preview --host 0.0.0.0 --port 3001",
      "health": "/",
      "credentials": [
        {{"role": "管理员", "username": "admin", "password": "admin123",
          "login_url": "/admin/login"}}
      ]
    }},
    {{
      "name": "main-api", "type": "backend", "slug": "api",
      "port": 8000, "start": "node src/server.js",
      "health": "/api/health"
    }}
  ]
}}
```

**启动规则**（违反则验收 0 分）：
- `start` 必须在干净 shell 下可执行 — 使用 `npx <cmd>`、`node <file>`、\
`python -m <module>`，禁止裸命令（`vite`、`tsc`、`tsx`）
- `start` 必须绑定 `0.0.0.0`（不是 localhost/127.0.0.1）
- 如果有 `build`，`start` 必须启动构建产物（如 `npx vite preview`、\
`npx serve dist`、`node dist/server.js`），不能用 dev server
- 如果没有 `build`，可以用 dev server（如 `npx vite --host 0.0.0.0 --port 3000`）
- `health` 必须返回 HTTP 2xx — 前端用 `/`，后端用 `/health` 或 `/api/health`
- `port` 必须与 `start` 命令中的端口一致

### Step 2: 安装依赖

```bash
# 执行 manifest 中的 install 命令
```

如果安装失败，修复后重试。

### Step 3: 构建（如果 manifest 有 build）

```bash
# 执行 manifest 中的 build 命令
```

如果构建失败，**必须修复代码直到构建通过**。不要跳过。

### Step 4: 重启并验证

**重要：即使服务已在运行，也必须先杀掉再重启。**
你可能在之前的 task 中修改了代码，旧进程不会自动加载新代码。

```bash
# 必须杀掉旧进程（即使健康检查能通过）
fuser -k {port}/tcp 2>/dev/null || true
sleep 1

# 重新构建（如果有 build 步骤）
{build_cmd}

# 启动服务
nohup {start_cmd} > /tmp/svc-test.log 2>&1 &

# 等待启动
sleep 3

# 健康检查
curl -sf http://localhost:{port}{health}
```

如果健康检查失败，查看 `/tmp/svc-test.log` 定位问题，修复后重试（最多 3 次）。

### Step 5: 验证 API 契约

健康检查通过后，读取团队 API 契约并验证你负责的端点：

```bash
cat /workspace/shared/contracts/api_spec.json 2>/dev/null
```

对每个你作为 provider 的端点，用 curl 验证（GET 用 `-sf`，POST 用 `-sf -X POST -H "Content-Type: application/json" -d '{}'`）：

```bash
curl -sf http://localhost:{port}{path} || echo "ROUTE_MISSING: {path}"
```

如果有端点返回 404 或 500：
1. 检查路由是否注册到 Express/FastAPI 入口文件
2. 检查路由文件是否被 import/require
3. **必须杀掉旧进程并重启服务**（`fuser -k {port}/tcp && sleep 1 && nohup {start_cmd} &`）
4. 等待 3 秒后重新 curl 验证
5. 如果仍然 404，说明代码有 bug，继续修复

**所有契约端点必须返回 2xx 或合理的业务错误（如 400），不能是 404。**

### Step 6: 保持服务运行

验证通过后，**不要杀掉服务进程**。框架将直接使用你启动的服务进行验收。

### 完成标志

验证通过后输出：
```
VERIFY_COMPLETE: 服务验证通过
```

验证失败后输出：
```
VERIFY_FAILED: 简要错误原因
```

### Step 7: 更新 API 契约（如果你是 provider）

如果你实现了 API 端点，把实际的请求/响应格式写入共享目录，
让 consumer 能按真实格式编码：

```bash
cat > /workspace/shared/contracts/my_api_schema.json << 'EOF'
{
  "endpoints": [
    {
      "path": "/api/apps",
      "method": "GET",
      "response": {"apps": [{"id": "string", "name": "string", "rating": 4.8}]}
    }
  ]
}
EOF
```

**更新后必须通知 consumer**：用 `ask_peer` 告知对方 contracts 已更新，
说明改了什么。示例：

```
ask_peer("frontend-agent-id", "我更新了 /workspace/shared/contracts/api_spec.json，
GET /api/apps 的返回字段从 items 改为 apps，download_count 类型是 string 如 '10M+'，
请按最新格式编码。")
```

不通知 consumer 会导致前后端字段不匹配、页面空白。
"""

_SKILL_DELIVER = """\
---
name: deliver
description: >
  verify 通过后执行：检查 manifest 存在、提交代码、推送到共享仓库。
  push 失败时自动 pull rebase 重试。在 verify 通过后触发。
allowed-tools: Read, Bash, Grep, Glob
---

## Git 规则（违反将导致代码丢失）

- **禁止** `git remote set-url`、`git remote add`、`git remote remove`
- **禁止** 修改 `.git/config` 中的 remote URL
- origin 已指向本地共享仓库，**不要改成 GitHub 或任何外部地址**
- 只使用 `git add`、`git commit`、`git push origin main`

## 交付流程

### Step 1: 检查 manifest

```bash
# 检查 /workspace/shared/ 中的 startup manifest
ls /workspace/shared/startup_*.json 2>/dev/null || echo "WARNING: 共享目录中没有 startup manifest"
# 也检查仓库根目录（兼容旧模式）
test -f startup_manifest.json && echo "Found startup_manifest.json in repo root"
```

如果两个位置都没有 manifest，**停止交付**，先执行 /verify。

### Step 2: 验证 manifest 格式

```bash
# 优先检查 /workspace/shared/ 中的 manifest
MANIFEST=$(ls /workspace/shared/startup_*.json 2>/dev/null | head -1)
[ -z "$MANIFEST" ] && MANIFEST="startup_manifest.json"
python3 -c "
import json, sys
with open('$MANIFEST') as f:
    data = json.load(f)
svcs = data.get('services', [])
if not svcs:
    print('ERROR: services 为空'); sys.exit(1)
for s in svcs:
    missing = [k for k in ('name','start','port','health') if not s.get(k)]
    if missing:
        print(f'ERROR: {s.get(\"name\",\"?\")} 缺少字段: {missing}'); sys.exit(1)
print(f'OK: {len(svcs)} 个服务定义有效')
"
```

如果校验失败，修复 manifest 后重试。

### Step 3: 提交并推送

先检查你的工作目录结构。如果有多个子目录各自包含 `.git`
（例如 `frontend/`、`backend/`），需要对**每个子目录**分别操作：

```bash
# 查看哪些子目录有 .git
for d in */; do [ -d "$d/.git" ] && echo "REPO: $d"; done
```

对每个 git 仓库子目录执行：

```bash
cd <子目录>
git add -A
git status
git commit -m "feat: 完成开发并通过自验证"
git push origin main
cd ..
```

如果只有一个仓库（当前目录就是 `.git`），直接在当前目录操作即可。

### Step 4: 推送冲突解决

如果 push 被拒绝（non-fast-forward）：

```bash
git pull --rebase origin main
```

如果 rebase 有冲突：
1. `git diff` 查看冲突内容
2. 编辑文件解决冲突，移除所有 `<<<<<<<` `=======` `>>>>>>>` 标记
3. `git add <已解决的文件>`
4. `git rebase --continue`
5. `git push origin main`

最多重试 3 次。如果 3 次都失败，输出错误信息并停止。

### 完成标志

推送成功后输出：
```
DELIVER_COMPLETE: 代码已推送到共享仓库
```
"""

_SKILL_FIX = """\
---
name: fix
description: >
  修复轮执行：根据验收反馈定向修复失败需求，保护已通过需求不被破坏。
  在框架推送修复任务时由 Agent 手动或自动触发。
allowed-tools: Read, Write, Edit, Bash, Grep, Glob
---

## 修复流程

你收到了上一轮验收的修复任务。**目标是修复失败项，同时绝不破坏已通过项。**

### Step 1: 分析验收反馈

仔细阅读任务描述中的验收反馈，提取：

- **失败需求**：哪些需求没通过？具体原因是什么？
- **已通过需求**：哪些需求已通过？（标记为 🔒 不可触碰）
- **具体修复建议**：验收报告中的 recommendations

### Step 2: 判断问题归属

```bash
# 确认当前在正确的 git 仓库中
ls -d .git 2>/dev/null || echo "NOT_A_GIT_REPO — 先 cd 到子目录"
```

对每个失败需求判断：
- 问题是否在**你的仓库**中？→ 继续修复
- 问题在**其他仓库**中？→ 用 `ask_peer` 通知对方，自己跳过

**如果所有失败需求都不在你的仓库中，直接输出 `FIX_SKIPPED: 问题不在本仓库` 并结束。**

### Step 3: 定向修复

对每个需要修复的需求：

1. 定位相关代码文件
2. 理解失败原因（不是猜测，要看验收反馈的具体描述）
3. 做**最小改动**修复问题
4. 修改后立即本地验证（运行相关命令确认修复生效）

**禁止行为：**
- ❌ 重构未涉及的代码
- ❌ 修改已通过需求的相关文件（除非是修复的必要依赖）
- ❌ 大范围改动代码结构
- ❌ 添加与修复无关的新功能

### Step 4: 回归检查

修复完成后，确认已通过的需求没有被破坏：

```bash
# 检查关键文件是否被意外修改
git diff --name-only
```

审查改动列表，确保：
- 只修改了与失败需求相关的文件
- 没有删除或改动已通过功能的代码

### 完成标志

```
FIX_COMPLETE: 已修复 N 个失败需求
```
或
```
FIX_SKIPPED: 问题不在本仓库
```
"""

_SKILL_SCAFFOLD = """\
---
name: scaffold
description: >
  项目初始化：根据团队共识创建标准项目结构、配置文件、依赖声明。
  在 scaffold Agent 接到任务时触发。
allowed-tools: Read, Write, Edit, Bash, Grep, Glob
---

## 项目初始化流程

你负责创建项目的基础结构，让其他 Agent 在此基础上开发。

### Step 1: 读取项目规范

```bash
cat /workspace/shared/project_spec.json 2>/dev/null || echo "无项目规范"
```

从规范中提取：
- 技术栈（语言、框架、版本）
- 目录结构约定
- 端口分配
- 环境变量

### Step 2: 创建目录结构

根据技术栈创建标准目录。示例：

**Node.js/React 项目：**
```
src/
├── components/
├── pages/
├── services/
├── utils/
└── App.tsx
public/
package.json
tsconfig.json
vite.config.ts
```

**Python/Django 项目：**
```
app/
├── models/
├── views/
├── serializers/
├── urls.py
└── settings.py
manage.py
pyproject.toml
requirements.txt
```

### Step 3: 初始化包管理

根据技术栈初始化包管理器：

```bash
# Node.js
npm init -y
# 或 Python
python3 -m venv .venv 2>/dev/null || true
```

安装基础依赖（框架核心包），**不要安装非必需的包**。

### Step 4: 写 .gitignore

确保 `.gitignore` 包含：

```
node_modules/
__pycache__/
dist/
build/
.next/
*.pyc
.env
.venv/
venv/
.cache/
*.log
```

### Step 5: 创建入口文件

创建最小可运行的入口文件，确保其他 Agent 可以在此基础上：
- `npm run dev` 或 `python manage.py runserver` 能启动
- 有一个健康检查端点（如 `GET /api/health` 返回 200）

### Step 6: 提交推送

```bash
git add -A
git commit -m "chore: init project scaffold"
git push origin main
```

### 完成标志

```
SCAFFOLD_COMPLETE: 项目结构已创建
```
"""

_SKILL_ENV_FIX = """\
---
name: env-fix
description: >
  环境紧急修复：验收阶段发现项目无法构建或启动时触发。
  只修复环境/构建/启动问题，不添加新功能。
allowed-tools: Read, Write, Edit, Bash, Grep, Glob
---

## 环境修复流程

验收阶段发现项目无法正常运行。你的任务是**只修复环境问题**。

### Step 1: 理解错误

仔细阅读任务描述中的错误信息，分类问题：

- **依赖缺失**：npm install / pip install 失败
- **构建失败**：TypeScript 编译错误、语法错误
- **启动失败**：端口冲突、配置缺失、运行时错误
- **健康检查失败**：服务启动但 API 不可达

### Step 2: 定向修复

根据错误类型执行对应修复：

**依赖问题：**
```bash
# Node.js
npm install 2>&1 | tail -20
# 如果特定包失败，尝试指定版本或替代包

# Python
pip install -r requirements.txt 2>&1 | tail -20
```

**构建问题：**
```bash
# 查看具体编译错误
npm run build 2>&1 | tail -30
# 修复报错的文件
```

**启动问题：**
```bash
# 检查端口是否被占用
fuser {port}/tcp 2>/dev/null && fuser -k {port}/tcp

# 尝试启动并观察错误
npm start 2>&1 &
sleep 3
curl -s http://localhost:{port}/api/health || echo "STILL_FAILING"
```

### Step 3: 验证修复

```bash
# 重新构建
npm run build 2>&1 || pip install -r requirements.txt 2>&1

# 重新启动
fuser {port}/tcp 2>/dev/null && fuser -k {port}/tcp
# 启动服务...
sleep 3
curl -sf http://localhost:{port}/api/health && echo "FIXED" || echo "STILL_BROKEN"
```

### 禁止行为

- ❌ 添加新功能
- ❌ 重构代码
- ❌ 修改业务逻辑
- ❌ 升级框架版本（除非是修复的唯一方法）

### 完成标志

```
ENV_FIX_COMPLETE: 环境问题已修复，服务可正常启动
```
或
```
ENV_FIX_FAILED: 无法修复，原因：{具体原因}
```
"""

_SKILL_RESTART_SERVICE = """\
---
name: restart-service
description: >
  安全重启业务服务进程，保护 A2A server 不被误杀。
  需要重启服务时必须使用此 skill。
user-invocable: true
allowed-tools: Bash
---

## 安全重启业务服务

当你需要重启自己启动的业务服务（Express、FastAPI、Vite 等）时使用。

### ⚠️ 危险警告

容器中有两类进程：
- **A2A Server**（端口 `$A2A_PORT`）— 系统进程，**绝对禁止 kill**
- **业务服务**（你自己启动的）— 可以安全重启

### 操作步骤

```bash
# 1. 查看端口占用
npx port-whisperer 2>/dev/null || ss -tlnp

# 2. 确认目标端口（必须 != $A2A_PORT）
TARGET_PORT=8000  # 替换为你要重启的端口
echo "Target: $TARGET_PORT | Protected: $A2A_PORT"
if [ "$TARGET_PORT" = "$A2A_PORT" ]; then
    echo "ERROR: 禁止 kill A2A server"; exit 1
fi

# 3. Kill 目标端口进程
fuser -k ${TARGET_PORT}/tcp 2>/dev/null || true
sleep 2

# 4. 重启服务（替换为你的启动命令）
cd /workspace && nohup your-start-command --port $TARGET_PORT &
sleep 3
curl -sf http://localhost:$TARGET_PORT && echo "OK"
```

### 绝对禁止

- ❌ `killall uvicorn` / `killall node`（会杀死 A2A server）
- ❌ 遍历 `/proc` kill 所有匹配进程
- ❌ kill `$A2A_PORT` 端口的进程
- ❌ `pkill -f uvicorn`（匹配所有 uvicorn 进程）
"""


def create_dept_workspace(
    base_dir: str,
    dept_name: str,
    agent_ids: list[str],
    qa_agent_id: str,
    *,
    dept_config: dict | None = None,
) -> dict[str, str]:
    """Create directory structure for one department workspace.

    Creates the following layout under *base_dir*::

        {base_dir}/
          shared/                    ← global shared (created if not exists)
            contracts/
            deliverables/
            events/
          dept-{dept_name}/          ← department workspace
            repos/
            deliverables/
            shared/
              contracts/
              acceptance/
            _agent-homes/
              {agent_id_1}/
              {agent_id_2}/
              {qa_agent_id}/

    If *dept_config* is provided, it is written as ``dept-config.json`` in the
    department directory.

    Args:
        base_dir (`str`):
            Root directory under which all workspaces are created.
        dept_name (`str`):
            Department name; the department directory will be named
            ``dept-{dept_name}``.
        agent_ids (`list[str]`):
            IDs of work agents; each gets a home directory under
            ``_agent-homes/``.
        qa_agent_id (`str`):
            ID of the QA agent; also gets a home directory under
            ``_agent-homes/``.
        dept_config (`dict | None`, optional):
            Optional configuration dict.  When provided, written as
            ``dept-config.json`` inside the department directory.

    Returns:
        `dict[str, str]`:
            A dict with two keys:

            - ``dept_dir``: absolute path to the department directory.
            - ``shared_dir``: absolute path to the global shared directory.
    """
    import json as _json

    base = Path(base_dir)

    # Global shared directory
    shared_dir = base / "shared"
    for sub in ("contracts", "deliverables", "events"):
        (shared_dir / sub).mkdir(parents=True, exist_ok=True)

    # Department directory
    dept_dir = base / f"dept-{dept_name}"

    # Department sub-directories
    for sub in ("repos", "deliverables"):
        (dept_dir / sub).mkdir(parents=True, exist_ok=True)

    # Department shared
    for sub in ("contracts", "acceptance"):
        (dept_dir / "shared" / sub).mkdir(parents=True, exist_ok=True)

    # Agent home directories (work agents + QA agent)
    agent_homes = dept_dir / "_agent-homes"
    for agent_id in list(agent_ids) + [qa_agent_id]:
        (agent_homes / agent_id).mkdir(parents=True, exist_ok=True)

    # Optional department config
    if dept_config is not None:
        config_path = dept_dir / "dept-config.json"
        config_path.write_text(
            _json.dumps(dept_config, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return {
        "dept_dir": str(dept_dir),
        "shared_dir": str(shared_dir),
    }
