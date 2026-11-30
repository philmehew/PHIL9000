"""Bridge each discovery route into one shared proposal evidence shape.

Pure Python — no Home Assistant imports (guarded by tests/test_purity.py).

Part of the one-proposal-pipeline plan (docs/unified-proposal-pipeline.md,
decision E1): a recorded demonstration and a nightly-learned pattern are
different derivations, but from the moment a proposal exists they run through
one pipeline. This module is the single place that knows how to *read* each
origin and fill the shared :class:`PatternEvidence`; everything downstream
(dedup via :func:`analyser.evidence_trigger_key`, the review card, the
authoring switch) reads only that common shape and never branches on origin.

It is deliberately a *view*, not a compiler: the deterministic build keeps its
two richer sources (``pattern_native.compile_behaviour`` reads the ordered
sequence; ``recording.direct_native_automation`` reads the raw capture buckets
and timings — see decision E3's spike finding). Evidence carries what dedup,
review and the LLM prompt need, nothing a compiler needs to reproduce exact
demonstrated timing.
"""

from __future__ import annotations

from .models import BehaviourStep, PatternEvidence
from .recording import normalise_press_state


def pattern_evidence_from_recording_demo(demo: dict) -> PatternEvidence | None:
    """Rebuild recorded evidence from a stored native-automation ``demo`` dict.

    The nightly reads the persisted registry (not the spent session), so a
    created recorded automation's captured triggers are turned back into the
    same ordered steps — normalised the same way — so its chain can be reserved
    against re-proposal. Returns None for anything that is not a recording demo
    (a ``kind: pattern`` learned candidate carries no ``triggers`` list).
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
