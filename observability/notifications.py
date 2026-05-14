"""User notification fan-out (SSE + Web Push + SMS stub).

Fully wired in P-G.4 Task 6. This file currently only exposes the
function signature so :class:`api.views_skill_proposal.SkillProposalViewSet`
can import it without circular concerns.
"""


def notify_proposal_ready(proposal):
    """Send SSE / push / SMS notification for a new SkillProposal.

    Args:
        proposal (:class:`execution.models.SkillProposal`):
            The freshly-created proposal to announce.

    Returns:
        ``None`` -- this is a stub; Task 6 fleshes out the fan-out logic.
    """
    return None
