# -*- coding: utf-8 -*-
"""HiveCore Backend API Client — HTTP client for container→Django communication.

Used by ContainerOrchestrator (running inside ECS) to fetch project data
from the Django backend via REST API, instead of connecting to the DB directly.

This keeps the database behind Django's auth/connection-pool layer and
allows the container to remain a lightweight execution environment.

Usage::

    client = HiveCoreAPIClient(
        base_url=os.environ.get("BACKEND_PUBLIC_URL", "https://mainapi.yisuitec.com"),
        auth_token="internal-service-token",
    )
    project = await client.get_project(project_id)
    requirements = await client.get_requirements(conversation_id)
    team_members = await client.get_team_members(project_id)
"""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

#: Refresh endpoint for expired-but-within-grace internal service tokens.
#: See ``authentication/backends.py`` (REFRESH_GRACE = 24h) and
#: ``backend/urls.py`` — the path is registered WITHOUT a trailing slash.
_TOKEN_REFRESH_PATH = "/api/v1/internal/tokens/refresh"


class HiveCoreAPIClient:
    """Async HTTP client for the Django backend API.

    All methods return parsed JSON dicts/lists. Raises on HTTP errors.

    Args:
        base_url: Django backend root URL (e.g. ``https://mainapi.yisuitec.com``).
        auth_token: Internal service token for ``Authorization`` header.
        timeout: HTTP request timeout in seconds.
    """

    def __init__(
        self,
        base_url: str,
        auth_token: str,
        timeout: int = 30,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_token = auth_token
        self.timeout = timeout
        self._client: Any = None  # lazy httpx.AsyncClient
        # Lazy sync client — only instantiated when the P-G.4 sync
        # helpers (``post`` / ``get`` / ``decide_proposal``) run.
        # Reused across the entire orchestrator-instance lifetime so
        # the 24h polling loop (~8 640 GETs worst-case) amortises one
        # TCP/TLS handshake.
        self._sync_http: Any = None  # lazy httpx.Client

    async def _get_client(self) -> Any:
        """Get or create the httpx async client."""
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                headers={
                    "Authorization": f"Bearer {self.auth_token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTP client(s)."""
        if self._client:
            await self._client.aclose()
            self._client = None
        if self._sync_http is not None:
            try:
                self._sync_http.close()
            except Exception:
                logger.warning(
                    "sync httpx.Client close failed; ignoring",
                    exc_info=True,
                )
            self._sync_http = None

    # ------------------------------------------------------------------
    # Token refresh on 401
    # ------------------------------------------------------------------

    def _apply_new_token(self, new_token: str) -> None:
        """Swap the auth token on this client and both httpx instances.

        Also mirrors the token into ``BACKEND_AUTH_TOKEN`` so any code that
        re-reads the environment (e.g. ``_v115_check_and_refresh_token``,
        container restarts) picks up the fresh value.

        Args:
            new_token (`str`):
                The freshly issued internal service token.
        """
        self.auth_token = new_token
        os.environ["BACKEND_AUTH_TOKEN"] = new_token
        for http in (self._client, self._sync_http):
            if http is not None:
                http.headers["Authorization"] = f"Bearer {new_token}"

    async def _refresh_token_async(self) -> bool:
        """Exchange the (expired) token for a fresh one after a 401.

        Internal tokens expire after 2h (``MAX_AGE``) but remain
        exchangeable for 24h (``REFRESH_GRACE``) via the refresh endpoint.
        Long rounds (fix_round loops) routinely exceed 2h, so a 401 here
        usually means "expired", not "invalid".

        Returns:
            `bool`:
                True when a new token was obtained and applied.
        """
        try:
            client = await self._get_client()
            resp = await client.post(_TOKEN_REFRESH_PATH)
            if resp.status_code == 200:
                new_token = (resp.json() or {}).get("token", "")
                if new_token:
                    self._apply_new_token(new_token)
                    logger.warning(
                        "[token-refresh] internal token refreshed after 401",
                    )
                    return True
            logger.warning(
                "[token-refresh] refresh rejected: HTTP %d %s",
                resp.status_code, resp.text[:200],
            )
        except Exception as exc:
            logger.warning("[token-refresh] refresh error: %s", exc)
        return False

    def _refresh_token_sync(self) -> bool:
        """Synchronous twin of :meth:`_refresh_token_async`.

        Returns:
            `bool`:
                True when a new token was obtained and applied.
        """
        try:
            client = self._get_sync_http()
            resp = client.post(_TOKEN_REFRESH_PATH)
            if resp.status_code == 200:
                new_token = (resp.json() or {}).get("token", "")
                if new_token:
                    self._apply_new_token(new_token)
                    logger.warning(
                        "[token-refresh] internal token refreshed after 401",
                    )
                    return True
            logger.warning(
                "[token-refresh] refresh rejected: HTTP %d %s",
                resp.status_code, resp.text[:200],
            )
        except Exception as exc:
            logger.warning("[token-refresh] refresh error: %s", exc)
        return False

    # ------------------------------------------------------------------
    # Generic helpers
    # ------------------------------------------------------------------

    async def _get(self, path: str, params: dict | None = None) -> Any:
        """Send GET request and return parsed JSON."""
        client = await self._get_client()
        resp = await client.get(path, params=params)
        if resp.status_code == 401 and await self._refresh_token_async():
            resp = await client.get(path, params=params)
        resp.raise_for_status()
        return resp.json()

    async def _get_paginated(
        self,
        path: str,
        params: dict | None = None,
        max_items: int = 200,
    ) -> list[dict]:
        """Fetch all pages from a DRF paginated endpoint.

        Handles both paginated (``results`` key) and non-paginated responses.

        Args:
            path: API path.
            params: Query parameters.
            max_items: Safety cap on total items fetched.

        Returns:
            List of result dicts.
        """
        params = dict(params or {})
        all_items: list[dict] = []

        while True:
            data = await self._get(path, params)

            # DRF pagination: {"count": N, "next": url, "results": [...]}
            if isinstance(data, dict) and "results" in data:
                all_items.extend(data["results"])
                next_url = data.get("next")
                if not next_url or len(all_items) >= max_items:
                    break
                # Extract query params from next URL for next request
                from urllib.parse import urlparse, parse_qs

                parsed = urlparse(next_url)
                params.update(
                    {k: v[0] for k, v in parse_qs(parsed.query).items()}
                )
            elif isinstance(data, list):
                # Non-paginated response
                all_items.extend(data)
                break
            else:
                break

        return all_items[:max_items]

    async def _post(self, path: str, json_data: dict | None = None) -> Any:
        """Send POST request and return parsed JSON."""
        client = await self._get_client()
        resp = await client.post(path, json=json_data)
        if resp.status_code == 401 and await self._refresh_token_async():
            resp = await client.post(path, json=json_data)
        resp.raise_for_status()
        return resp.json()

    async def _patch(self, path: str, json_data: dict) -> Any:
        """Send PATCH request and return parsed JSON."""
        client = await self._get_client()
        resp = await client.patch(path, json=json_data)
        if resp.status_code == 401 and await self._refresh_token_async():
            resp = await client.patch(path, json=json_data)
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Execution Round
    # ------------------------------------------------------------------

    async def get_execution_round(self, round_id: str) -> dict:
        """Fetch execution round details.

        Returns:
            Dict with keys: id, project, project_name, requirement_text,
            options, status, parsed_spec, etc.
        """
        return await self._get(f"/api/v1/execution/rounds/{round_id}/")

    async def update_execution_phase(
        self,
        round_id: str,
        phase: str,
        **extra: Any,
    ) -> None:
        """Update execution round phase via callback.

        Uses the init-callback endpoint to update phase and optional fields.

        Args:
            round_id: Execution round UUID.
            phase: New execution_phase value.
            **extra: Additional fields to update.
        """
        try:
            await self._post(
                "/api/v1/execution/init-callback/",
                {
                    "execution_round_id": round_id,
                    "phase": phase,
                    **extra,
                },
            )
        except Exception:
            logger.warning(
                "Failed to update execution phase to %s", phase,
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Project
    # ------------------------------------------------------------------

    async def get_project(self, project_id: str | int) -> dict:
        """Fetch project details.

        Returns:
            Dict with keys: id, name, description, status, phase,
            main_conversation, team_members, etc.
        """
        return await self._get(f"/api/v1/projects/{project_id}/")

    async def mark_round_waiting_user(
        self,
        round_id: str,
        *,
        agent_id: str = "",
        task_id: str = "",
        request_id: str = "",
        question: str = "",
        scope: str = "task_runtime",
        question_digest: str = "",
    ) -> dict | None:
        """Mark an execution round as ``waiting_user`` (P3 user-gate).

        Called by the ContainerOrchestrator's user-gate scanner when an
        agent task blocks on ``request_confirmation``. Best-effort: failures
        are logged, never raised, so the scan loop keeps running.

        Args:
            round_id: Execution round UUID.
            agent_id: Agent that raised the confirmation.
            task_id: The blocked task's board id.
            request_id: Unique id of this confirmation request.
            question: The question surfaced to the user (audit only).
        """
        try:
            return await self._post(
                f"/api/v1/execution/rounds/{round_id}/mark-waiting-user/",
                {
                    "agent_id": agent_id,
                    "task_id": task_id,
                    "request_id": request_id,
                    "question": question,
                    "scope": scope,
                    "question_digest": question_digest,
                },
            )
        except Exception:
            logger.warning(
                "Failed to mark round %s waiting_user", round_id,
                exc_info=True,
            )
            return None

    async def save_continuation_key(
        self, round_id: str, continuation_s3_key: str,
    ) -> None:
        """Persist a rescue-uploaded continuation tarball key.

        Called by the user-gate watcher after an overdraft
        ``user_gate_abort`` rescue upload, so the backend sweeper can
        fail the round without losing its in-flight work. Best-effort:
        failures are logged, never raised.

        Args:
            round_id: Execution round UUID.
            continuation_s3_key: OSS key of the uploaded repos tarball.
        """
        try:
            await self._post(
                f"/api/v1/execution/rounds/{round_id}/save-continuation/",
                {"continuation_s3_key": continuation_s3_key},
            )
        except Exception:
            logger.warning(
                "Failed to save continuation key for round %s", round_id,
                exc_info=True,
            )

    async def get_project_context(self, project_id: str | int) -> dict:
        """Fetch project context (used for agent prompts).

        Returns:
            Dict with project context data.
        """
        return await self._get(f"/api/v1/projects/{project_id}/context/")

    # ------------------------------------------------------------------
    # Requirements
    # ------------------------------------------------------------------

    async def get_requirements(self, conversation_id: str | int) -> list[dict]:
        """Fetch all requirements for a conversation.

        Each requirement dict contains:
            id, content, type, delivery_standards, created_at

        Args:
            conversation_id: Conversation ID (from project.main_conversation).

        Returns:
            List of requirement dicts.
        """
        return await self._get_paginated(
            "/api/v1/requirements/",
            params={"conversation": str(conversation_id)},
            max_items=100,
        )

    # ------------------------------------------------------------------
    # Team Members
    # ------------------------------------------------------------------

    async def get_team_members(self, project_id: str | int) -> list[dict]:
        """Fetch all team members for a project.

        Each member dict contains:
            id, agent (nested: id, name, agent_no, duty, avatar),
            role, status, joined_at

        Args:
            project_id: Project ID.

        Returns:
            List of team member dicts.
        """
        return await self._get_paginated(
            "/api/v1/team-members/",
            params={"project": str(project_id)},
            max_items=50,
        )

    # ------------------------------------------------------------------
    # Files
    # ------------------------------------------------------------------

    async def get_project_files(self, project_id: str | int) -> list[dict]:
        """Fetch all uploaded files for a project.

        Each file dict contains:
            id, name, file_type, size, url, content_status, etc.

        Args:
            project_id: Project ID.

        Returns:
            List of file dicts.
        """
        return await self._get_paginated(
            "/api/v1/files/",
            params={"project": str(project_id)},
            max_items=50,
        )

    # ------------------------------------------------------------------
    # Design Sessions
    # ------------------------------------------------------------------

    async def get_design_sessions(
        self, project_id: str | int
    ) -> list[dict]:
        """Fetch design sessions for a project.

        Each session dict contains:
            id, status, epgz_s3_key, state_summary, etc.

        Args:
            project_id: Project ID.

        Returns:
            List of design session dicts.
        """
        return await self._get_paginated(
            "/api/v1/design/sessions/",
            params={
                "project": str(project_id),
                "status": "active",
            },
            max_items=10,
        )

    # ------------------------------------------------------------------
    # Requirement change detection
    # ------------------------------------------------------------------

    async def check_requirement_changes(
        self,
        conversation_id: str | int,
        known_requirement_ids: set[str | int],
    ) -> dict[str, list[dict]]:
        """Detect requirement changes by comparing with known state.

        Fetches current requirements from DB and compares with the set
        of IDs the orchestrator already knows about.

        Args:
            conversation_id: Conversation ID.
            known_requirement_ids: Set of requirement IDs from initial fetch.

        Returns:
            Dict with keys:
                added: List of new requirement dicts.
                removed: List of IDs no longer present.
                current: Full current requirement list.
        """
        current = await self.get_requirements(conversation_id)
        current_ids = {str(r["id"]) for r in current}
        known_ids = {str(rid) for rid in known_requirement_ids}

        added = [r for r in current if str(r["id"]) not in known_ids]
        removed = [rid for rid in known_ids if rid not in current_ids]

        return {
            "added": added,
            "removed": removed,
            "current": current,
        }

    # ------------------------------------------------------------------
    # Synchronous helpers (P-G.4 Task 7)
    #
    # These are deliberately blocking — the user-consent gate
    # ``_wait_for_skill_approval`` is a pure-sync helper that the
    # orchestrator wraps via ``asyncio.to_thread``. Async wrappers
    # would force the gate to be async too, which the unit tests
    # (MagicMock-based) intentionally avoid.
    # ------------------------------------------------------------------

    def _sync_headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.auth_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _get_sync_http(self) -> Any:
        """Lazy-init the shared synchronous ``httpx.Client``.

        Returns:
            `httpx.Client`:
                Singleton for the duration of the API-client lifetime.
                One TCP/TLS handshake amortised across all sync calls
                (matters because the proposal poll loop can issue
                thousands of GETs over a 24h window).
        """
        if self._sync_http is None:
            import httpx

            self._sync_http = httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout,
                headers=self._sync_headers(),
            )
        return self._sync_http

    def post(self, path: str, body: dict | None = None) -> Any:
        """Synchronous POST returning parsed JSON.

        Args:
            path (`str`):
                API path relative to ``base_url``.
            body (`dict | None`):
                JSON-encodable body.

        Returns:
            `Any`:
                Parsed JSON response.
        """
        client = self._get_sync_http()
        resp = client.post(path, json=body or {})
        if resp.status_code == 401 and self._refresh_token_sync():
            resp = client.post(path, json=body or {})
        resp.raise_for_status()
        return resp.json()

    def patch(self, path: str, body: dict | None = None) -> Any:
        """Synchronous PATCH returning parsed JSON.

        Used by the post-create evaluation pipeline to attach
        ``test_run_summary`` / ``quality_score`` / ``preview_md`` /
        ``scenarios_dump`` to an existing SkillRelease row.
        """
        client = self._get_sync_http()
        resp = client.patch(path, json=body or {})
        if resp.status_code == 401 and self._refresh_token_sync():
            resp = client.patch(path, json=body or {})
        resp.raise_for_status()
        return resp.json()

    def get(self, path: str, params: dict | None = None) -> Any:
        """Synchronous GET returning parsed JSON.

        Args:
            path (`str`):
                API path relative to ``base_url``.
            params (`dict | None`):
                Query parameters.

        Returns:
            `Any`:
                Parsed JSON response (dict or list).
        """
        client = self._get_sync_http()
        resp = client.get(path, params=params)
        if resp.status_code == 401 and self._refresh_token_sync():
            resp = client.get(path, params=params)
        resp.raise_for_status()
        return resp.json()

    def decide_proposal(
        self,
        *,
        round_id,
        proposal_id,
        final_skills: list[str],
    ) -> Any:
        """Auto-reject (or approve) a SkillProposal from the orchestrator.

        Used by ``_wait_for_skill_approval`` on the 24h timeout path.

        Args:
            round_id:
                UUID of the execution round.
            proposal_id (`int`):
                Primary key of the SkillProposal row.
            final_skills (`list[str]`):
                The decided skill list. ``[]`` is the canonical
                auto-reject signal.

        Returns:
            `Any`:
                Parsed JSON response from the ``/decide/`` endpoint.
        """
        return self.post(
            f"/api/v1/rounds/{round_id}/skill-proposals/"
            f"{proposal_id}/decide/",
            {"final_skills": list(final_skills)},
        )

    # ------------------------------------------------------------------
    # Finalize callback
    # ------------------------------------------------------------------

    async def finalize_execution(
        self,
        round_id: str,
        result: dict,
    ) -> None:
        """Report execution completion to Django backend.

        Args:
            round_id: Execution round UUID.
            result: Execution result dict (success, outputs, etc.).
        """
        try:
            await self._post(
                "/api/v1/execution/finalize-callback/",
                {
                    "execution_round_id": round_id,
                    "result": result,
                },
            )
        except Exception:
            logger.warning(
                "Failed to send finalize callback",
                exc_info=True,
            )

    async def ingest_timeline_event(
        self,
        *,
        event_type: str,
        project_id: str,
        agent_id: str = "",
        message: str = "",
        metadata: dict | None = None,
        node_id: str = "",
    ) -> None:
        """Send a TimelineEvent to Django's ingest endpoint.

        Round-table R3 / R4 consumers use this to push consensus
        decisions and per-agent task plans back into the Django
        snapshot tables (ProjectDecision / AgentTaskItem) via
        ``IngestTimelineView._dual_write_snapshot``.

        Failures are logged but never raised — the orchestration loop
        must keep running even if the side-channel write fails.

        Args:
            event_type: TimelineEvent type tag (e.g. ``decision``,
                ``task_board_updated``).
            project_id: Django Project pk as string.
            agent_id: Optional agent identifier; per-event branch may
                fall back to ``metadata`` fields when blank.
            message: Short human-readable summary stored on
                ``TimelineEvent.message``.
            metadata: Payload dict, schema depends on ``event_type``.
            node_id: Optional task graph node id.
        """
        body = {
            "event_type": event_type,
            "project_id": project_id,
            "agent_id": agent_id,
            "node_id": node_id,
            "message": (message or "")[:500],
            "metadata": metadata or {},
        }
        try:
            await self._post(
                "/api/v1/observability/ingest/timeline/",
                body,
            )
        except Exception:
            logger.warning(
                "Failed to ingest timeline event type=%s",
                event_type,
                exc_info=True,
            )
