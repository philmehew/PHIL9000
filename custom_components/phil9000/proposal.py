"""Bridge each discovery route into one shared proposal evidence shape.

Pure Python — no Home Assistant imports (guarded by tests/test_purity.py).

Part of the one-proposal-pipeline plan (docs/unified-proposal-pipeline.md,
decision E1): a recorded demonstration and a nightly-learned pattern are
different derivations, but from the moment a proposal exists they run through
one pipeline. This module is the single place that knows how to *read* each
origin and fill the shared :class:`PatternEvidence`; everything downstream
(dedup via :func:`analyser.evidence_signature`, the review card, the authoring
switch) reads only that common shape and never branches on origin.

It is deliberately a *view*, not a compiler: the deterministic build keeps its
two richer sources (``pattern_native.compile_behaviour`` reads the ordered
sequence; ``recording.direct_native_automation`` reads the raw capture buckets
and timings — see decision E3's spike finding). Evidence carries what dedup,
review and the LLM prompt need, nothing a compiler needs to reproduce exact
demonstrated timing.
"""

from __future__ import annotations

from datetime import UTC

from .models import Behaviour, BehaviourStep, PatternEvidence
from .recording import (
    RecordingSession,
    normalise_press_state,
    state_to_action,
)


def pattern_evidence_from_behaviour(behaviour: Behaviour) -> PatternEvidence:
    """Evidence for a nightly-discovered pattern.

    The pattern's steps, actions and schedule fill the shared shape directly;
    ``occurrences`` is the (to-be-audited) support count and ``description``
    rides as ``notes``. A ``rec-``-prefixed id (a proposal materialised from a
    demonstration) is tagged recorded so cross-origin dedup is honest.
    """
    from .recording import BEHAVIOUR_ID_PREFIX

    origin = "recorded" if behaviour.id.startswith(BEHAVIOUR_ID_PREFIX) else "learned"
    return PatternEvidence(
        origin=origin,
        triggers=list(behaviour.steps),
        actions=list(behaviour.actions),
        weekdays=set(behaviour.weekdays),
        time_start=behaviour.time_start,
        time_end=behaviour.time_end,
        occurrences=behaviour.occurrences,
        notes=behaviour.description,
        created_at=behaviour.created_at,
    )


def pattern_evidence_from_recording(session: RecordingSession) -> PatternEvidence:
    """Evidence for a user-demonstrated rule.

    Captured triggers become ordered steps — a press timestamp is normalised to
    any-change (``*``) exactly as the prompt and compiler treat it, so a demo
    and a pattern learned from the same presses share a key. Captured actions
    are reduced to the replayable service calls ``state_to_action`` derives. A
    single demonstration carries no inferred schedule (the notes, if any, are
    the only hint and are kept as ``notes``), and no occurrence history.
    """
    steps: list[BehaviourStep] = []
    for item in session.triggers:
        steps.append(
            BehaviourStep(entity_id=item.entity_id, to_state=normalise_press_state(item.to_state))
        )
    actions = []
    for item in session.actions:
        action = state_to_action(item.entity_id, item.to_state)
        if action is not None:
            actions.append(action)
    return PatternEvidence(
        origin="recorded",
        triggers=steps,
        actions=actions,
        weekdays=set(),
        time_start=None,
        time_end=None,
        occurrences=0,
        notes=session.notes.strip(),
        created_at=session.started_at.astimezone(UTC).isoformat() if session.started_at else None,
    )


def pattern_evidence_from_recording_demo(demo: dict) -> PatternEvidence | None:
    """Rebuild recorded evidence from a stored native-automation ``demo`` dict.

    The nightly reads the persisted registry (not the spent session), so a
    created recorded automation's captured triggers are turned back into the
    same ordered steps — normalised the same way — so its chain can be reserved
    against re-proposal. Returns None for anything that is not a recording demo
    (a ``kind: pattern`` learned row carries no ``triggers`` list).
    """
    if demo.get("kind") == "pattern":
        return None
    triggers = demo.get("triggers")
    if not isinstance(triggers, list):
        return None
    steps: list[BehaviourStep] = []
    for item in triggers:
        if not isinstance(item, dict) or not item.get("entity_id"):
            continue
        steps.append(
            BehaviourStep(
                entity_id=str(item["entity_id"]),
                to_state=normalise_press_state(str(item.get("to_state") or "")),
            )
        )
    if not steps:
        return None
    return PatternEvidence(
        origin="recorded",
        triggers=steps,
        actions=[],
        weekdays=set(),
        time_start=None,
        time_end=None,
        occurrences=0,
        notes=str(demo.get("notes") or ""),
        created_at=None,
    )
