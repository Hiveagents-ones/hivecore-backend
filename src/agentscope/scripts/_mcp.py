# -*- coding: utf-8 -*-
"""MCP (Model Context Protocol) client management utilities.

This module provides:
- MCP server configuration parsing
- Client initialization and discovery
- Smithery integration
- Resource summarization
"""
from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING
from urllib.parse import quote

import httpx

if TYPE_CHECKING:
    from agentscope.mcp import StdIOStatefulClient, HttpStatefulClient


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
TRUSTED_MCP_DOMAINS: set[str] = {
    "github.com",
    "npmmirror.com",
    "npmjs.org",
    "anthropic.com",
    "smithery.ai",
    "server.smithery.ai",
}

MCP_SUMMARY_MAX_TOOLS: int = 6
MCP_DISCOVERY_TOPK: int = 3

# Smithery API configuration
SMITHERY_API_BASE: str = "https://registry.smithery.ai"
SMITHERY_WS_BASE: str = "https://server.smithery.ai"
SMITHERY_API_TIMEOUT: float = 30.0

# GitHub API configuration
GITHUB_API_BASE: str = "https://api.github.com"
GITHUB_API_TIMEOUT: float = 15.0


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@dataclass
class MCPServerConfig:
    """Configuration for an MCP server.

    Attributes:
        name: Server name identifier
        transport: Transport type ('sse' or 'stdio')
        url: Server URL for SSE transport
        command: Command for stdio transport
        args: Arguments for stdio transport
    """

    name: str
    transport: str = "sse"
    url: str = ""
    command: str = ""
    args: list[str] = field(default_factory=list)


def parse_mcp_server(raw: str) -> MCPServerConfig:
    """Parse MCP server configuration from command line string.

    Args:
        raw: Configuration string in format 'name,url' or 'name,transport,url'

    Returns:
        MCPServerConfig: Parsed configuration

    Raises:
        ValueError: If format is invalid
    """
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) == 2:
        return MCPServerConfig(name=parts[0], transport="sse", url=parts[1])
    elif len(parts) == 3:
        return MCPServerConfig(name=parts[0], transport=parts[1], url=parts[2])
    else:
        raise ValueError(f"Invalid MCP server format: {raw}")


# ---------------------------------------------------------------------------
# Client Initialization
# ---------------------------------------------------------------------------
async def initialize_mcp_clients(
    configs: list[MCPServerConfig] | None,
    *,
    enable_playwright: bool = False,
    enable_advisor: bool = True,
) -> tuple[list[Any], list[Any]]:
    """Initialize MCP clients from configurations.

    Args:
        configs: List of MCP server configurations
        enable_playwright: Whether to enable Playwright MCP
        enable_advisor: Whether to enable MCP Advisor

    Returns:
        tuple: (regular_clients, aa_side_clients)
    """
    from agentscope.mcp import StdIOStatefulClient, HttpStatefulClient

    clients: list[StdIOStatefulClient | HttpStatefulClient] = []
    aa_clients: list[StdIOStatefulClient | HttpStatefulClient] = []

    if configs:
        for cfg in configs:
            try:
                if cfg.transport == "stdio":
                    client = StdIOStatefulClient(
                        name=cfg.name,
                        command=cfg.command,
                        args=cfg.args,
                    )
                else:
                    client = HttpStatefulClient(name=cfg.name, url=cfg.url)
                await client.connect()
                clients.append(client)
                from ._observability import get_logger
                get_logger().info(f"[MCP] 已连接: {cfg.name} ({cfg.transport})")
            except Exception as exc:
                from ._observability import get_logger
                get_logger().warn(f"[MCP] 连接失败 {cfg.name}: {exc}")

    # Playwright MCP (if enabled)
    if enable_playwright:
        try:
            pw_client = StdIOStatefulClient(
                name="playwright",
                command="npx",
                args=["-y", "@anthropic-ai/mcp-server-playwright"],
            )
            await pw_client.connect()
            clients.append(pw_client)
            from ._observability import get_logger
            get_logger().info("[MCP] Playwright MCP 已连接")
        except Exception as exc:
            from ._observability import get_logger
            get_logger().warn(f"[MCP] Playwright MCP 连接失败: {exc}")

    # MCP Advisor (AA side)
    # See: https://mcpservers.org/servers/olaservo/mcp-advisor
    if enable_advisor:
        try:
            advisor_client = StdIOStatefulClient(
                name="mcp-advisor",
                command="npx",
                args=["-y", "mcp-advisor@latest"],
            )
            await advisor_client.connect()
            aa_clients.append(advisor_client)
            from ._observability import get_logger
            get_logger().info("[MCP] MCP Advisor 已连接 (AA side)")
        except Exception as exc:
            from ._observability import get_logger
            get_logger().warn(f"[MCP] MCP Advisor 连接失败: {exc}")

    return clients, aa_clients


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
async def discover_mcp_candidates(
    query: str,
    *,
    topk: int = MCP_DISCOVERY_TOPK,
    only_deployed: bool = True,
    only_verified: bool = False,
    sources: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Discover MCP server candidates based on query.

    This function queries multiple sources (Smithery, GitHub) to find
    MCP servers matching the given query. Results are merged and
    deduplicated, with Smithery results prioritized for remote deployment.

    Args:
        query: Search query for MCP servers (supports semantic search)
        topk: Maximum number of results per source
        only_deployed: Only return deployed servers from Smithery (default: True)
        only_verified: Only return verified servers from Smithery (default: False)
        sources: List of sources to search. Options: 'smithery', 'github'.
                 Default: ['smithery', 'github']

    Returns:
        list: List of candidate server configurations with keys:
            - name: Server display name
            - qualifiedName: Unique identifier (owner/repo)
            - description: Server description
            - transport: 'websocket' or 'stdio'
            - url: Connection URL or GitHub repo URL
            - source: 'smithery' or 'github'
            - stars: Star count (GitHub only)
            - verified: Whether server is verified (Smithery only)
            - useCount: Number of users (Smithery only)

    Example:
        >>> candidates = await discover_mcp_candidates("3D modeling CAD")
        >>> for c in candidates:
        ...     print(f"[{c['source']}] {c['name']}: {c['description']}")
    """
    import asyncio
    from ._observability import get_logger
    logger = get_logger()

    if sources is None:
        sources = ["smithery", "github"]

    logger.info(f"[MCP Discovery] 搜索: {query} (来源: {', '.join(sources)})")

    all_candidates: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    # Prepare async tasks for parallel search
    tasks: list[tuple[str, Any]] = []

    if "smithery" in sources:
        # Build Smithery search query with filters
        smithery_query = query
        if only_deployed:
            smithery_query = f"{smithery_query} is:deployed"
        if only_verified:
            smithery_query = f"{smithery_query} is:verified"

        async def search_smithery() -> list[dict[str, Any]]:
            results = await discover_mcp_via_smithery(smithery_query, topk=topk)
            for r in results:
                r["source"] = "smithery"
            return results

        tasks.append(("smithery", search_smithery()))

    if "github" in sources:
        async def search_github() -> list[dict[str, Any]]:
            results = await discover_mcp_via_github(query, topk=topk, min_stars=5)
            return results

        tasks.append(("github", search_github()))

    # Execute searches in parallel
    if tasks:
        results = await asyncio.gather(*[t[1] for t in tasks], return_exceptions=True)

        for (source_name, _), result in zip(tasks, results):
            if isinstance(result, Exception):
                logger.warn(f"[MCP Discovery] {source_name} 搜索失败: {result}")
                continue

            for candidate in result:
                # Deduplicate by qualified name
                qn = candidate.get("qualifiedName", candidate.get("name", ""))
                if qn and qn not in seen_names:
                    seen_names.add(qn)
                    all_candidates.append(candidate)

    # Sort: Smithery (remote) first, then by stars/useCount
    def sort_key(c: dict[str, Any]) -> tuple[int, int]:
        # Smithery (websocket) gets priority
        is_remote = 0 if c.get("transport") == "websocket" else 1
        # Then by popularity
        popularity = c.get("stars", 0) or c.get("useCount", 0)
        return (is_remote, -popularity)

    all_candidates.sort(key=sort_key)

    logger.info(
        f"[MCP Discovery] 共发现 {len(all_candidates)} 个候选服务器 "
        f"(Smithery: {sum(1 for c in all_candidates if c.get('source') == 'smithery')}, "
        f"GitHub: {sum(1 for c in all_candidates if c.get('source') == 'github')})"
    )

    return all_candidates


async def build_clients_from_candidates(
    candidates: list[dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
    auto_extract_github: bool = True,
) -> list[Any]:
    """Build MCP clients from discovered candidates.

    Supports both Smithery (WebSocket) and GitHub (stdio) sources.
    For GitHub sources, automatically extracts configuration from README.

    Args:
        candidates: List of candidate configurations
        config: Optional configuration to pass to Smithery servers
        auto_extract_github: Whether to auto-extract config from GitHub READMEs

    Returns:
        list: List of connected MCP clients
    """
    from agentscope.mcp import StdIOStatefulClient, HttpStatefulClient
    from ._observability import get_logger
    logger = get_logger()

    clients: list[StdIOStatefulClient | HttpStatefulClient] = []

    for candidate in candidates:
        name = candidate.get("name", "unknown")
        transport = candidate.get("transport", "websocket")
        url = candidate.get("url", "")
        qualified_name = candidate.get("qualifiedName", "")
        source = candidate.get("source", "")

        try:
            # Handle GitHub source: extract config from README
            if source == "github" and auto_extract_github:
                logger.info(f"[MCP] 从 GitHub 提取配置: {qualified_name}")
                github_config = await extract_mcp_config_from_github(qualified_name)

                if github_config and github_config.get("can_auto_run"):
                    client = StdIOStatefulClient(
                        name=github_config.get("name", name),
                        command=github_config.get("command", ""),
                        args=github_config.get("args", []),
                    )
                    await client.connect()
                    clients.append(client)
                    logger.info(
                        f"[MCP] GitHub 自动连接成功: {name} "
                        f"({github_config.get('command')} {' '.join(github_config.get('args', []))})"
                    )
                else:
                    logger.warn(
                        f"[MCP] GitHub 仓库 {qualified_name} 需要手动安装，跳过自动连接。"
                        f"请参考: {url}"
                    )
                continue

            # Handle Smithery source: WebSocket connection
            if transport == "websocket" and qualified_name:
                ws_url = _build_smithery_ws_url(qualified_name, config)
                client = HttpStatefulClient(name=name, url=ws_url)
                await client.connect()
                clients.append(client)
                logger.info(f"[MCP] Smithery 连接成功: {name}")
                continue

            # Handle explicit stdio config (already has command/args)
            if transport == "stdio" and candidate.get("command"):
                client = StdIOStatefulClient(
                    name=name,
                    command=candidate.get("command", ""),
                    args=candidate.get("args", []),
                )
                await client.connect()
                clients.append(client)
                logger.info(f"[MCP] StdIO 连接成功: {name}")
                continue

            # Fallback: HTTP connection
            if url:
                client = HttpStatefulClient(name=name, url=url)
                await client.connect()
                clients.append(client)
                logger.info(f"[MCP] HTTP 连接成功: {name}")

        except Exception as exc:
            logger.warn(f"[MCP] 自动连接失败 {name}: {exc}")

    return clients


def _build_smithery_ws_url(
    qualified_name: str,
    config: dict[str, Any] | None = None,
) -> str:
    """Build Smithery WebSocket URL for a server.

    Args:
        qualified_name: Server's qualified name (e.g., 'owner/repo')
        config: Optional configuration dict to encode

    Returns:
        str: WebSocket URL with encoded config
    """
    base_url = f"{SMITHERY_WS_BASE}/{qualified_name}/ws"
    if config:
        config_json = json.dumps(config, ensure_ascii=False)
        config_b64 = base64.b64encode(config_json.encode()).decode()
        return f"{base_url}?config={config_b64}"
    return base_url


# ---------------------------------------------------------------------------
# Smithery Integration
# ---------------------------------------------------------------------------
def _get_smithery_api_key() -> str | None:
    """Get Smithery API key from environment.

    Checks these environment variables in order:
    1. SMITHERY_API_KEY
    2. SMITHERY_TOKEN

    Returns:
        str | None: API key if found, None otherwise
    """
    return os.environ.get("SMITHERY_API_KEY") or os.environ.get("SMITHERY_TOKEN")


async def discover_mcp_via_smithery(
    query: str,
    *,
    topk: int = MCP_DISCOVERY_TOPK,
) -> list[dict[str, Any]]:
    """Discover MCP servers via Smithery registry.

    This function queries the Smithery Registry API to find MCP servers
    matching the given query. The API uses semantic search, so the query
    can be natural language describing what you need.

    Environment Variables:
        SMITHERY_API_KEY: Required. Get one at https://smithery.ai/account/api-keys

    Args:
        query: Search query (supports semantic search and filters like
               'is:deployed', 'is:verified', 'owner:xxx')
        topk: Maximum number of results (default: 3)

    Returns:
        list: List of server configurations, each containing:
            - name: Display name
            - qualifiedName: Unique identifier
            - description: Server description
            - transport: 'websocket'
            - url: WebSocket connection URL
            - verified: Verification status
            - useCount: Usage count
            - homepage: Project homepage

    Raises:
        No exceptions raised; returns empty list on error.

    Example:
        >>> servers = await discover_mcp_via_smithery("3D CAD modeling")
        >>> for s in servers:
        ...     print(f"{s['name']}: {s['description']}")
    """
    from ._observability import get_logger
    logger = get_logger()

    api_key = _get_smithery_api_key()
    if not api_key:
        logger.warn(
            "[Smithery] 未设置 SMITHERY_API_KEY 环境变量，无法进行 MCP 自动发现。"
            "请访问 https://smithery.ai/account/api-keys 获取 API Key"
        )
        return []

    try:
        async with httpx.AsyncClient(timeout=SMITHERY_API_TIMEOUT) as client:
            response = await client.get(
                f"{SMITHERY_API_BASE}/servers",
                params={
                    "q": query,
                    "page": 1,
                    "pageSize": topk,
                },
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                },
            )

            if response.status_code != 200:
                logger.warn(
                    f"[Smithery] API 请求失败: {response.status_code} {response.text}"
                )
                return []

            data = response.json()
            servers = data.get("servers", [])

            # Transform to standard candidate format
            candidates: list[dict[str, Any]] = []
            for server in servers:
                qualified_name = server.get("qualifiedName", "")
                candidates.append({
                    "name": server.get("displayName", qualified_name),
                    "qualifiedName": qualified_name,
                    "description": server.get("description", ""),
                    "transport": "websocket",
                    "url": _build_smithery_ws_url(qualified_name),
                    "verified": server.get("verified", False),
                    "useCount": server.get("useCount", 0),
                    "homepage": server.get("homepage", ""),
                    "iconUrl": server.get("iconUrl", ""),
                })

            return candidates

    except httpx.TimeoutException:
        logger.warn("[Smithery] API 请求超时")
        return []
    except Exception as exc:
        logger.warn(f"[Smithery] API 请求异常: {exc}")
        return []


async def get_smithery_server_details(
    qualified_name: str,
) -> dict[str, Any] | None:
    """Get detailed information about a specific Smithery server.

    Args:
        qualified_name: Server's qualified name (e.g., 'owner/repo')

    Returns:
        dict | None: Server details including connection schema, or None on error
    """
    from ._observability import get_logger
    logger = get_logger()

    api_key = _get_smithery_api_key()
    if not api_key:
        logger.warn("[Smithery] 未设置 SMITHERY_API_KEY")
        return None

    try:
        async with httpx.AsyncClient(timeout=SMITHERY_API_TIMEOUT) as client:
            response = await client.get(
                f"{SMITHERY_API_BASE}/servers/{quote(qualified_name, safe='')}",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                },
            )

            if response.status_code != 200:
                logger.warn(
                    f"[Smithery] 获取服务器详情失败: {response.status_code}"
                )
                return None

            return response.json()

    except Exception as exc:
        logger.warn(f"[Smithery] 获取服务器详情异常: {exc}")
        return None


async def build_clients_from_smithery_configs(
    configs: list[dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
) -> list[Any]:
    """Build MCP clients from Smithery configurations.

    Args:
        configs: List of Smithery configuration dicts
        config: Optional configuration to pass to servers

    Returns:
        list: List of connected MCP clients
    """
    return await build_clients_from_candidates(configs, config=config)


# ---------------------------------------------------------------------------
# GitHub Search Integration
# ---------------------------------------------------------------------------
def _get_github_token() -> str | None:
    """Get GitHub API token from environment.

    Checks these environment variables in order:
    1. GITHUB_TOKEN
    2. GH_TOKEN
    3. GITHUB_API_TOKEN

    Returns:
        str | None: API token if found, None otherwise (unauthenticated requests are limited)
    """
    return (
        os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or os.environ.get("GITHUB_API_TOKEN")
    )


async def discover_mcp_via_github(
    query: str,
    *,
    topk: int = MCP_DISCOVERY_TOPK,
    min_stars: int = 5,
) -> list[dict[str, Any]]:
    """Discover MCP servers via GitHub Search API.

    Searches GitHub repositories for MCP servers matching the query.
    This is useful for finding community MCP servers that may not be
    registered in Smithery or other registries.

    Environment Variables:
        GITHUB_TOKEN: Optional. Increases rate limit from 10 to 30 requests/min.

    Args:
        query: Search query (e.g., "3D modeling", "CAD", "OpenSCAD")
        topk: Maximum number of results (default: 3)
        min_stars: Minimum stars filter (default: 5)

    Returns:
        list: List of server configurations, each containing:
            - name: Repository name
            - qualifiedName: Full repo name (owner/repo)
            - description: Repository description
            - transport: 'stdio' (GitHub repos typically need local installation)
            - url: GitHub repository URL
            - stars: Star count
            - homepage: Project homepage or repo URL

    Example:
        >>> servers = await discover_mcp_via_github("OpenSCAD 3D")
        >>> for s in servers:
        ...     print(f"{s['name']} ({s['stars']} stars)")
    """
    from ._observability import get_logger
    logger = get_logger()

    # Build search query: must include "mcp" and user's query
    search_query = f"mcp {query} in:name,description,readme"

    logger.info(f"[GitHub] 搜索 MCP 仓库: {search_query}")

    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "HiveCore-MCP-Discovery",
    }

    # Add auth token if available (increases rate limit)
    token = _get_github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with httpx.AsyncClient(timeout=GITHUB_API_TIMEOUT) as client:
            response = await client.get(
                f"{GITHUB_API_BASE}/search/repositories",
                params={
                    "q": search_query,
                    "sort": "stars",
                    "order": "desc",
                    "per_page": min(topk * 2, 30),  # Fetch extra for filtering
                },
                headers=headers,
            )

            if response.status_code == 403:
                logger.warn("[GitHub] API 速率限制，请设置 GITHUB_TOKEN 环境变量")
                return []

            if response.status_code != 200:
                logger.warn(f"[GitHub] API 请求失败: {response.status_code}")
                return []

            data = response.json()
            repos = data.get("items", [])

            # Filter and transform results
            candidates: list[dict[str, Any]] = []
            for repo in repos:
                stars = repo.get("stargazers_count", 0)
                if stars < min_stars:
                    continue

                full_name = repo.get("full_name", "")
                candidates.append({
                    "name": repo.get("name", ""),
                    "qualifiedName": full_name,
                    "description": repo.get("description", "") or "",
                    "transport": "stdio",  # GitHub repos need local install
                    "url": repo.get("html_url", ""),
                    "stars": stars,
                    "homepage": repo.get("homepage") or repo.get("html_url", ""),
                    "language": repo.get("language", ""),
                    "source": "github",
                })

                if len(candidates) >= topk:
                    break

            logger.info(f"[GitHub] 找到 {len(candidates)} 个 MCP 仓库")
            return candidates

    except httpx.TimeoutException:
        logger.warn("[GitHub] API 请求超时")
        return []
    except Exception as exc:
        logger.warn(f"[GitHub] API 请求异常: {exc}")
        return []


async def get_github_repo_readme(
    full_name: str,
) -> str | None:
    """Fetch README content from a GitHub repository.

    Useful for extracting installation instructions and configuration
    details for MCP servers found via GitHub search.

    Args:
        full_name: Repository full name (e.g., 'ahujasid/blender-mcp')

    Returns:
        str | None: README content (markdown), or None on error
    """
    from ._observability import get_logger
    logger = get_logger()

    headers = {
        "Accept": "application/vnd.github.v3.raw",
        "User-Agent": "HiveCore-MCP-Discovery",
    }

    token = _get_github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with httpx.AsyncClient(timeout=GITHUB_API_TIMEOUT) as client:
            response = await client.get(
                f"{GITHUB_API_BASE}/repos/{full_name}/readme",
                headers=headers,
            )

            if response.status_code == 200:
                return response.text
            return None

    except Exception as exc:
        logger.warn(f"[GitHub] 获取 README 失败: {exc}")
        return None


def parse_mcp_config_from_readme(readme_content: str) -> list[dict[str, Any]]:
    """Parse MCP server configurations from README content.

    Extracts mcpServers configurations from README markdown,
    typically found in JSON code blocks.

    Args:
        readme_content: README markdown content

    Returns:
        list: List of MCP server configurations, each containing:
            - name: Server name
            - command: Command to run (e.g., 'uvx', 'npx', 'python')
            - args: Arguments list
            - env: Optional environment variables
            - install_type: 'uvx', 'npx', 'python', or 'other'
            - can_auto_run: Whether it can be run without manual installation
    """
    configs: list[dict[str, Any]] = []

    # Find JSON blocks containing mcpServers
    json_pattern = r'```(?:json)?\s*\n(\{[^`]*"mcpServers"[^`]*\})\s*\n```'
    matches = re.findall(json_pattern, readme_content, re.DOTALL | re.IGNORECASE)

    for match in matches:
        try:
            # Clean up the JSON (handle trailing commas, etc.)
            cleaned = re.sub(r',\s*}', '}', match)
            cleaned = re.sub(r',\s*]', ']', cleaned)

            data = json.loads(cleaned)
            mcp_servers = data.get("mcpServers", {})

            for name, config in mcp_servers.items():
                command = config.get("command", "")
                args = config.get("args", [])
                env = config.get("env", {})

                # Determine install type and auto-run capability
                install_type = "other"
                can_auto_run = False

                if command in ("uvx", "npx"):
                    install_type = command
                    can_auto_run = True
                elif command == "cmd" and args and "uvx" in args:
                    install_type = "uvx"
                    can_auto_run = True
                elif command == "cmd" and args and "npx" in args:
                    install_type = "npx"
                    can_auto_run = True
                elif "python" in command.lower():
                    install_type = "python"
                    can_auto_run = False  # Usually needs local setup

                configs.append({
                    "name": name,
                    "command": command,
                    "args": args,
                    "env": env,
                    "install_type": install_type,
                    "can_auto_run": can_auto_run,
                })

        except json.JSONDecodeError:
            continue

    # Deduplicate by name, prefer auto-runnable configs
    seen: dict[str, dict[str, Any]] = {}
    for cfg in configs:
        name = cfg["name"]
        if name not in seen or (cfg["can_auto_run"] and not seen[name]["can_auto_run"]):
            seen[name] = cfg

    return list(seen.values())


async def extract_mcp_config_from_github(
    full_name: str,
) -> dict[str, Any] | None:
    """Extract MCP configuration from a GitHub repository.

    Fetches README and parses MCP server configuration for use with
    StdIOStatefulClient.

    Args:
        full_name: Repository full name (e.g., 'ahujasid/blender-mcp')

    Returns:
        dict | None: MCP configuration with keys:
            - name: Server name
            - command: Command to run
            - args: Arguments list
            - env: Environment variables
            - install_type: 'uvx', 'npx', 'python', or 'other'
            - can_auto_run: Whether it can be auto-started
            - readme_url: URL to README
            - repo_url: URL to repository

        Returns None if no config found.

    Example:
        >>> config = await extract_mcp_config_from_github("ahujasid/blender-mcp")
        >>> if config and config['can_auto_run']:
        ...     client = StdIOStatefulClient(
        ...         name=config['name'],
        ...         command=config['command'],
        ...         args=config['args'],
        ...     )
    """
    from ._observability import get_logger
    logger = get_logger()

    readme = await get_github_repo_readme(full_name)
    if not readme:
        logger.warn(f"[GitHub] 无法获取 {full_name} 的 README")
        return None

    configs = parse_mcp_config_from_readme(readme)
    if not configs:
        logger.warn(f"[GitHub] {full_name} README 中未找到 MCP 配置")
        return None

    # Return the best config (prefer auto-runnable)
    best_config = None
    for cfg in configs:
        if cfg["can_auto_run"]:
            best_config = cfg
            break
        if best_config is None:
            best_config = cfg

    if best_config:
        best_config["readme_url"] = f"https://github.com/{full_name}#readme"
        best_config["repo_url"] = f"https://github.com/{full_name}"
        best_config["qualifiedName"] = full_name

    return best_config


async def build_client_from_github_config(
    config: dict[str, Any],
) -> Any | None:
    """Build an MCP client from GitHub-extracted configuration.

    Args:
        config: Configuration dict from extract_mcp_config_from_github()

    Returns:
        Connected MCP client, or None if connection fails
    """
    from agentscope.mcp import StdIOStatefulClient
    from ._observability import get_logger
    logger = get_logger()

    if not config.get("can_auto_run"):
        logger.warn(
            f"[GitHub] {config.get('name', '?')} 需要手动安装，无法自动连接。"
            f"请参考: {config.get('repo_url', '')}"
        )
        return None

    name = config.get("name", "unknown")
    command = config.get("command", "")
    args = config.get("args", [])

    try:
        client = StdIOStatefulClient(
            name=name,
            command=command,
            args=args,
        )
        await client.connect()
        logger.info(f"[GitHub] 成功连接: {name} ({command} {' '.join(args)})")
        return client

    except Exception as exc:
        logger.warn(f"[GitHub] 连接失败 {name}: {exc}")
        return None


# ---------------------------------------------------------------------------
# Summarization
# ---------------------------------------------------------------------------
async def summarize_mcp_clients(
    clients: list[Any],
) -> tuple[str, list[dict[str, Any]]]:
    """Summarize available tools from MCP clients.

    Args:
        clients: List of connected MCP clients

    Returns:
        tuple: (summary_text, resource_handles)
    """
    if not clients:
        return "", []

    summaries: list[str] = []
    resource_handles: list[dict[str, Any]] = []

    for client in clients:
        try:
            tools = await client.list_tools()
            tool_names = [t.get("name", "?") for t in tools[:MCP_SUMMARY_MAX_TOOLS]]
            extra = f" (+{len(tools) - MCP_SUMMARY_MAX_TOOLS} more)" if len(tools) > MCP_SUMMARY_MAX_TOOLS else ""
            summaries.append(f"- {client.name}: {', '.join(tool_names)}{extra}")

            # Collect resource handles
            for tool in tools:
                resource_handles.append({
                    "client": client.name,
                    "tool": tool.get("name", ""),
                    "description": tool.get("description", ""),
                })
        except Exception as exc:
            summaries.append(f"- {client.name}: (工具列表获取失败: {exc})")

    summary_text = "可用 MCP 工具:\n" + "\n".join(summaries) if summaries else ""
    return summary_text, resource_handles


async def advisor_hints(aa_clients: list[Any]) -> str:
    """Get hints from MCP Advisor clients.

    Args:
        aa_clients: List of AA-side MCP clients (typically MCP Advisor)

    Returns:
        str: Advisor hints text
    """
    if not aa_clients:
        return ""

    hints: list[str] = []
    for client in aa_clients:
        if client.name == "mcp-advisor":
            try:
                # Call advisor for hints
                result = await client.call_tool("get_hints", {})
                if result:
                    hints.append(f"MCP Advisor 建议:\n{json.dumps(result, ensure_ascii=False, indent=2)}")
            except Exception as exc:
                hints.append(f"MCP Advisor 获取建议失败: {exc}")

    return "\n".join(hints)


# ---------------------------------------------------------------------------
# High-Level API (for AA usage)
# ---------------------------------------------------------------------------
async def auto_discover_and_connect(
    query: str,
    *,
    topk: int = MCP_DISCOVERY_TOPK,
    only_deployed: bool = True,
    config: dict[str, Any] | None = None,
) -> tuple[list[Any], str]:
    """Auto-discover MCP servers and connect to them.

    This is the main entry point for AA to dynamically discover and connect
    to MCP servers based on a natural language query.

    Args:
        query: Natural language description of needed capability
               (e.g., "3D modeling", "CAD design", "web scraping")
        topk: Maximum number of servers to connect
        only_deployed: Only use deployed (remote) servers
        config: Optional configuration to pass to servers

    Returns:
        tuple: (connected_clients, summary_text)
            - connected_clients: List of connected MCP client instances
            - summary_text: Human-readable summary of available tools

    Example:
        >>> clients, summary = await auto_discover_and_connect("3D CAD modeling")
        >>> print(summary)
        可用 MCP 工具:
        - openscad-mcp: render_scad, export_stl, preview (+2 more)

        >>> # Use the tools via toolkit
        >>> toolkit.register_mcp_clients(clients)
    """
    from ._observability import get_logger
    logger = get_logger()

    logger.info(f"[MCP Auto] 开始自动发现: {query}")

    # Step 1: Discover candidates
    candidates = await discover_mcp_candidates(
        query,
        topk=topk,
        only_deployed=only_deployed,
    )

    if not candidates:
        logger.info("[MCP Auto] 未找到匹配的 MCP 服务器")
        return [], "未找到匹配的 MCP 服务器"

    # Log discovered servers
    for c in candidates:
        logger.info(
            f"[MCP Auto] 发现: {c['name']} - {c['description'][:50]}..."
            f" (verified={c.get('verified', False)}, uses={c.get('useCount', 0)})"
        )

    # Step 2: Connect to candidates
    clients = await build_clients_from_candidates(candidates, config=config)

    if not clients:
        return [], "发现了服务器但连接失败"

    # Step 3: Summarize tools
    summary, _ = await summarize_mcp_clients(clients)

    logger.info(f"[MCP Auto] 成功连接 {len(clients)} 个服务器")
    return clients, summary


async def search_mcp_for_capability(
    capability: str,
    *,
    topk: int = 5,
) -> list[dict[str, Any]]:
    """Search for MCP servers that provide a specific capability.

    This is a search-only function that returns candidates without connecting.
    Useful for AA to preview available options before deciding which to use.

    Args:
        capability: Description of the capability needed
                   (e.g., "generate 3D models", "edit images", "access databases")
        topk: Maximum number of results

    Returns:
        list: List of candidate servers with their details

    Example:
        >>> candidates = await search_mcp_for_capability("3D modeling CAD")
        >>> for c in candidates:
        ...     print(f"- {c['name']}: {c['description']}")
        ...     print(f"  Verified: {c['verified']}, Users: {c['useCount']}")
    """
    return await discover_mcp_candidates(
        capability,
        topk=topk,
        only_deployed=True,
        only_verified=False,
    )


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------
async def shutdown_mcp_clients(clients: list[Any]) -> None:
    """Shutdown and disconnect all MCP clients.

    Args:
        clients: List of MCP clients to shutdown
    """
    from ._observability import get_logger
    logger = get_logger()
    for client in clients:
        try:
            await client.close()
            logger.info(f"[MCP] 已断开: {client.name}")
        except Exception as exc:
            logger.warn(f"[MCP] 断开失败 {client.name}: {exc}")


__all__ = [
    # Constants
    "TRUSTED_MCP_DOMAINS",
    "MCP_SUMMARY_MAX_TOOLS",
    "MCP_DISCOVERY_TOPK",
    "SMITHERY_API_BASE",
    "SMITHERY_WS_BASE",
    "GITHUB_API_BASE",
    # Configuration
    "MCPServerConfig",
    "parse_mcp_server",
    # Initialization
    "initialize_mcp_clients",
    # Discovery (Multi-source)
    "discover_mcp_candidates",
    "build_clients_from_candidates",
    # Smithery Integration
    "discover_mcp_via_smithery",
    "get_smithery_server_details",
    "build_clients_from_smithery_configs",
    # GitHub Integration
    "discover_mcp_via_github",
    "get_github_repo_readme",
    "parse_mcp_config_from_readme",
    "extract_mcp_config_from_github",
    "build_client_from_github_config",
    # Summarization
    "summarize_mcp_clients",
    "advisor_hints",
    # High-Level API
    "auto_discover_and_connect",
    "search_mcp_for_capability",
    # Cleanup
    "shutdown_mcp_clients",
]
