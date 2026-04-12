"""Blueprint dataclasses for 三省 orchestration (Router/Planner/Reviewer/Dispatcher)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Fragment:
    """A non-overlapping work unit assigned to one agent."""

    fragment_id: str
    title: str
    description: str
    required_role: str
    acceptance: str
    domain: str = ""
    files_touched: list[str] = field(default_factory=list)
    word_count: int = 0
    deliverable_format: str = ""
    data_source: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Blueprint:
    """Structured plan produced by a domain Planner agent."""

    domain: str
    fragments: list[Fragment] = field(default_factory=list)
    integration: str = ""
    dependencies: list[tuple[str, str]] = field(default_factory=list)
    cross_domain_inputs: list[str] = field(default_factory=list)
    cross_domain_outputs: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Blueprint:
        """Parse a Blueprint from a raw dict (LLM output).

        Args:
            data (`dict[str, Any]`):
                Raw dict with optional fields matching Blueprint fields.

        Returns:
            `Blueprint`:
                Parsed Blueprint instance.
        """
        fragments = [
            Fragment(**{k: v for k, v in f.items() if k in Fragment.__dataclass_fields__})
            for f in data.get("fragments", [])
        ]

        raw_deps = data.get("dependencies", [])
        dependencies: list[tuple[str, str]] = []
        for dep in raw_deps:
            if isinstance(dep, dict):
                if "from" in dep and "to" in dep:
                    dependencies.append((str(dep["from"]), str(dep["to"])))
                else:
                    keys = list(dep.keys())
                    if len(keys) >= 2:
                        dependencies.append((str(dep[keys[0]]), str(dep[keys[1]])))
            elif isinstance(dep, (list, tuple)) and len(dep) >= 2:
                dependencies.append((str(dep[0]), str(dep[1])))

        return cls(
            domain=data.get("domain", ""),
            fragments=fragments,
            integration=data.get("integration", ""),
            dependencies=dependencies,
            cross_domain_inputs=data.get("cross_domain_inputs", []),
            cross_domain_outputs=data.get("cross_domain_outputs", []),
            extra={k: v for k, v in data.items() if k not in Blueprint.__dataclass_fields__},
        )


@dataclass
class ReviewCheck:
    """Single dimension check result from a Reviewer agent."""

    status: str  # "pass" | "warn" | "fail"
    note: str = ""


@dataclass
class ReviewResult:
    """Full review result for a Blueprint."""

    approved: bool
    checks: dict[str, ReviewCheck] = field(default_factory=dict)
    feedback: str = ""

    def has_fails(self) -> bool:
        """Return True if any check has status 'fail'."""
        return any(c.status == "fail" for c in self.checks.values())

    def has_only_warnings(self) -> bool:
        """Return True if there are no fails but at least one warning."""
        statuses = {c.status for c in self.checks.values()}
        return "fail" not in statuses and "warn" in statuses

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewResult:
        """Parse a ReviewResult from a raw dict.

        Args:
            data (`dict[str, Any]`):
                Raw dict with 'approved', 'checks', 'feedback' keys.

        Returns:
            `ReviewResult`:
                Parsed ReviewResult instance.
        """
        raw_checks = data.get("checks", {})
        checks: dict[str, ReviewCheck] = {}
        for name, val in raw_checks.items():
            if isinstance(val, dict):
                checks[name] = ReviewCheck(
                    status=val.get("status", "pass"),
                    note=val.get("note", ""),
                )
            elif isinstance(val, ReviewCheck):
                checks[name] = val

        return cls(
            approved=bool(data.get("approved", False)),
            checks=checks,
            feedback=data.get("feedback", ""),
        )


@dataclass
class FragmentAssignment:
    """Agent assignment for a single Fragment."""

    fragment_id: str
    agent_id: str
    role: str
    notes: str = ""


@dataclass
class DomainDispatch:
    """Dispatch result for a domain after Blueprint review."""

    domain: str
    assignments: list[FragmentAssignment] = field(default_factory=list)
    integrator_agent_id: str = ""
    dag_edges: list[tuple[str, str]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any], domain: str) -> DomainDispatch:
        """Parse a DomainDispatch from a raw dict.

        Args:
            data (`dict[str, Any]`):
                Raw dict with 'assignments', 'integrator_agent_id', 'dag_edges'.
            domain (`str`):
                The domain this dispatch belongs to.

        Returns:
            `DomainDispatch`:
                Parsed DomainDispatch instance.
        """
        assignments = [
            FragmentAssignment(
                fragment_id=a.get("fragment_id", ""),
                agent_id=a.get("agent_id", ""),
                role=a.get("role", ""),
                notes=a.get("notes", ""),
            )
            for a in data.get("assignments", [])
        ]

        raw_edges = data.get("dag_edges", [])
        dag_edges: list[tuple[str, str]] = []
        for edge in raw_edges:
            if isinstance(edge, (list, tuple)) and len(edge) >= 2:
                dag_edges.append((str(edge[0]), str(edge[1])))
            elif isinstance(edge, dict):
                dag_edges.append((str(edge.get("from", "")), str(edge.get("to", ""))))

        return cls(
            domain=domain,
            assignments=assignments,
            integrator_agent_id=data.get("integrator_agent_id", ""),
            dag_edges=dag_edges,
        )


@dataclass
class CrossDomainEdge:
    """A cross-domain dependency edge between two domain Blueprints."""

    from_domain: str
    to_domain: str
    output_description: str = ""
    input_description: str = ""
