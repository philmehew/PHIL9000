"""In-memory behaviour rows — the learning store the integration edits (Phase 5).

The detection engine that once matched a live event stream against these rows
was retired in Phase 4. Its matcher now lives in :mod:`support` as a *history
checker* (replay), not a runtime: PHIL9000's automations run natively in Home
Assistant. What remains here is simply the holder for the rows in
``behaviours.yaml`` — candidates, the dismissed memory, and any legacy row
awaiting conversion. No matching, no Home Assistant, fully deterministic.
"""

from __future__ import annotations

from .models import Behaviour


class BehaviourRegistry:
    """A dict-like store of the loaded behaviours, keyed by id.

    The nightly analysis adds discovered candidates, the panel removes rows the
    user deletes or turns into automations, and everything reads the mapping to
    render the panel, run the audit and build drafts. There is no step-entity
    index because nothing matches live events here (the retired matcher's
    replay logic lives in :mod:`support`).
    """

    def __init__(self, behaviours: list[Behaviour] | None = None) -> None:
        self.behaviours: dict[str, Behaviour] = {b.id: b for b in (behaviours or [])}

    def add_behaviour(self, behaviour: Behaviour) -> None:
        self.behaviours[behaviour.id] = behaviour

    def remove_behaviour(self, behaviour_id: str) -> None:
        self.behaviours.pop(behaviour_id, None)
