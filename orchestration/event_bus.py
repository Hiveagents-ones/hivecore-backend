"""In-process event bus for cross-department coordination in HiveCore."""

import time
from dataclasses import dataclass, field


@dataclass
class _Event:
    source: str
    event_type: str
    payload: dict
    target: str
    timestamp: float


@dataclass
class _Claim:
    dept: str
    req_id: str
    scope: str
    timestamp: float


class EventBus:
    """Simple in-memory event bus for the HiveCore orchestrator.

    A single instance is held by the Orchestrator and shared across the
    hierarchical execution flow. No thread safety is required because the
    Orchestrator is single-process asyncio.
    """

    def __init__(self) -> None:
        self._events: list[_Event] = []
        self._claims: list[_Claim] = []
        self._completed_depts: set[str] = set()

    # ------------------------------------------------------------------
    # Publishing

    def publish(
        self,
        source: str,
        event_type: str,
        payload: dict,
        target: str = "",
    ) -> None:
        """Append an event to the bus.

        Args:
            source (`str`):
                Identifier of the publisher, e.g. ``"dept-code"`` or
                ``"orchestrator"``.
            event_type (`str`):
                Semantic event type, e.g. ``"dependency_ready"``,
                ``"dept_complete"``, ``"fix_request"``.
            payload (`dict`):
                Arbitrary key-value data attached to the event.
            target (`str`, optional):
                Target department identifier. Empty string means broadcast.
        """
        event = _Event(
            source=source,
            event_type=event_type,
            payload=payload,
            target=target,
            timestamp=time.time(),
        )
        self._events.append(event)

        if event_type == "dept_complete":
            self._completed_depts.add(source)

    # ------------------------------------------------------------------
    # Querying events

    def get_events(self, *, target: str = "", since: float = 0.0) -> list[dict]:
        """Return events matching target and timestamp filter.

        Args:
            target (`str`, optional):
                Department to filter for. Returns events addressed to
                *target* or broadcast (empty-string target) events.
            since (`float`, optional):
                Unix timestamp lower bound (exclusive). Defaults to ``0.0``
                which returns all events.

        Returns:
            `list[dict]`:
                Matched events serialised as plain dicts.
        """
        results = []
        for ev in self._events:
            if ev.timestamp <= since:
                continue
            if target and ev.target and ev.target != target:
                continue
            results.append(
                {
                    "source": ev.source,
                    "event_type": ev.event_type,
                    "payload": ev.payload,
                    "target": ev.target,
                    "timestamp": ev.timestamp,
                }
            )
        return results

    # ------------------------------------------------------------------
    # Claiming requirements

    def claim(self, dept: str, req_id: str, scope: str) -> None:
        """Record a requirement claim by a department.

        Args:
            dept (`str`):
                Department identifier claiming the requirement.
            req_id (`str`):
                Requirement identifier being claimed.
            scope (`str`):
                Human-readable description of what this department handles
                for the requirement.
        """
        self._claims.append(
            _Claim(
                dept=dept,
                req_id=req_id,
                scope=scope,
                timestamp=time.time(),
            )
        )

    def get_claims(self, *, dept: str = "", req_id: str = "") -> list[dict]:
        """Return claims filtered by department and/or requirement.

        Args:
            dept (`str`, optional):
                Filter to claims by this department.
            req_id (`str`, optional):
                Filter to claims for this requirement.

        Returns:
            `list[dict]`:
                Matched claims serialised as plain dicts.
        """
        results = []
        for claim in self._claims:
            if dept and claim.dept != dept:
                continue
            if req_id and claim.req_id != req_id:
                continue
            results.append(
                {
                    "dept": claim.dept,
                    "req_id": claim.req_id,
                    "scope": claim.scope,
                    "timestamp": claim.timestamp,
                }
            )
        return results

    def get_unclaimed(self, all_req_ids: set[str]) -> set[str]:
        """Return requirement IDs from *all_req_ids* that have no claim.

        Args:
            all_req_ids (`set[str]`):
                Full set of requirement IDs to check.

        Returns:
            `set[str]`:
                Subset of *all_req_ids* not claimed by any department.
        """
        claimed = {claim.req_id for claim in self._claims}
        return all_req_ids - claimed

    # ------------------------------------------------------------------
    # Completion tracking

    def all_departments_complete(self, dept_ids: set[str]) -> bool:
        """Return True if every department in *dept_ids* has published dept_complete.

        Args:
            dept_ids (`set[str]`):
                Expected set of department identifiers.

        Returns:
            `bool`:
                ``True`` only when all provided dept_ids have completed.
        """
        return dept_ids.issubset(self._completed_depts)

    def reset_completion(self, dept_id: str = "") -> None:
        """Clear completion status.

        Args:
            dept_id (`str`, optional):
                If provided, remove only this department from the completed
                set. If empty, clear all completion records.
        """
        if dept_id:
            self._completed_depts.discard(dept_id)
        else:
            self._completed_depts.clear()
