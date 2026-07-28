"""Shared requirement-scope rules for round creation and worker startup."""


def requirement_scope_statuses(project, requirement_model, round_model):
    """Return statuses that belong to the next round.

    The result mirrors the worker reset policy: a first round includes all
    non-cancelled work, while a continuation includes new/failed work and
    only falls back to passed work when that set is empty.
    """
    if not project.main_conversation_id:
        return ()

    rows = requirement_model.objects.filter(
        conversation_id=project.main_conversation_id,
    )
    is_continuation = round_model.objects.filter(
        project=project,
        status="completed",
    ).exists()
    if not is_continuation:
        return ("active", "passed", "failed")

    if rows.filter(status__in=("active", "failed")).exists():
        return ("active", "failed")
    return ("active", "passed", "failed")


def requirements_for_round(project, requirement_model, round_model):
    """Return the structured requirement rows belonging to the next round."""
    statuses = requirement_scope_statuses(
        project,
        requirement_model,
        round_model,
    )
    if not statuses:
        return requirement_model.objects.none()
    return requirement_model.objects.filter(
        conversation_id=project.main_conversation_id,
        status__in=statuses,
    )
