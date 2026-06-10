# -*- coding: utf-8 -*-
"""Decide whether a project should get a web preview at all.

Background:
    Two independent code paths can create a ``PreviewSession``
    (``preview_tasks.start_preview_in_container`` and
    ``preview_views.ContainerPreviewReadyView``).  Without a shared
    gate, non-code projects (pure markdown / scripts) used to get
    ECI-backed Caddy routes that ultimately served nothing — the
    user saw 502.

    This module is the single guard those two entry points consult.
    The rule is intentionally *deny-list* shaped: only ~43% of
    projects have ``artifact_type`` / ``deployment_topology`` filled
    in (AA does not always succeed), so an allow-list would mistake
    half the real web projects for "no preview needed".
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from api.models import Project


def project_needs_web_preview(project: "Project | None") -> bool:
    """Return True iff the project should receive a web preview.

    Args:
        project (`Project | None`):
            The owning project.  ``None`` defaults to ``True``
            because we'd rather waste an idle ECI than hide a real
            web app behind a "no preview" screen.

    Returns:
        `bool`:
            ``False`` only when the project is *known* to be a non-
            web deliverable (pure document, or static-only script /
            library).  All other cases — including missing fields —
            return ``True``.
    """
    if project is None:
        return True

    artifact_type = (getattr(project, "artifact_type", "") or "").strip()
    topology = (getattr(project, "deployment_topology", "") or "").strip()

    if artifact_type == "document":
        return False
    if artifact_type == "code" and topology == "static":
        return False
    return True
