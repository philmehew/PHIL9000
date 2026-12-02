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

Since v0.20.0 this module is also the home of the ENRICHMENT contract: the
taught triggers and actions are copied by the deterministic compiler, never
authored, and the LLM's only writing surface is the small JSON add-on
(:func:`parse_enrichment`) that :func:`merge_enrichment` folds into the
skeleton. :func:`containment_errors` is the net that proves the skeleton
survives the fold.
"""

from __future__ import annotations

import json
from typing import Any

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


# -- the LLM's only writing surface: a structured add-on -----------------------

ENRICHMENT_KEYS = frozenset({"alias", "description", "conditions", "actions"})
# A demo enriches with a garnish, not a second automation: the caps keep one
# small model's reply inside the shape the containment net can prove.
ENRICHMENT_MAX_ENTRIES = 10
ENRICHMENT_MAX_CHARS = 4000


def parse_enrichment(payload: Any) -> tuple[dict[str, Any], list[str]]:
    """Accept or refuse the model's enrichment reply.

    The schema is a contract, not a suggestion: unknown keys are refused (the
    model may be reaching for `triggers` — the demonstration is the contract,
    the notes may only ADD), and every accepted value keeps its type. Returns
    (enrichment, errors); enrichment is empty whenever errors is not.
    """
    if not isinstance(payload, dict):
        return {}, ["the enrichment reply is not a JSON object"]
    errors: list[str] = []
    unknown = sorted(set(payload) - ENRICHMENT_KEYS)
    if unknown:
        errors.append(
            f"unknown keys {unknown} — only alias, description, conditions and actions "
            "may be added; the triggers and demonstrated actions are copied, not authored"
        )
    out: dict[str, Any] = {"alias": "", "description": "", "conditions": [], "actions": []}
    for key in ("alias", "description"):
        value = payload.get(key, "")
        if not isinstance(value, str):
            errors.append(f"{key} must be a string")
            continue
        out[key] = value.strip()
    for key in ("conditions", "actions"):
        value = payload.get(key, [])
        if not isinstance(value, list) or len(value) > ENRICHMENT_MAX_ENTRIES:
            errors.append(f"{key} must be a list of at most {ENRICHMENT_MAX_ENTRIES} entries")
            continue
        if any(not isinstance(entry, dict) or not entry for entry in value):
            errors.append(f"{key} entries must be non-empty Home Assistant mappings")
            continue
        out[key] = value
    try:
        if len(json.dumps(payload)) > ENRICHMENT_MAX_CHARS:
            errors.append("the enrichment reply is too large")
    except (TypeError, ValueError):
        errors.append("the enrichment reply holds values JSON cannot carry")
    return (out, []) if not errors else ({}, errors)


def merge_enrichment(skeleton: dict[str, Any], enrichment: dict[str, Any]) -> dict[str, Any]:
    """Fold the enrichment into the skeleton: triggers untouched, always.

    Conditions join the skeleton's (an enrichment `time` condition narrows
    when the demonstrated automation may run); actions APPEND after the
    demonstrated ones — a garnish never displaces the meal.
    """
    merged = {key: value for key, value in skeleton.items()}
    merged["conditions"] = [*(skeleton.get("conditions") or []), *enrichment["conditions"]]
    merged["actions"] = [*(skeleton.get("actions") or []), *enrichment["actions"]]
    return merged


def containment_errors(config: dict[str, Any], skeleton: dict[str, Any]) -> list[str]:
    """Prove the skeleton survived the fold — verbatim, wherever it sits.

    The deterministic compile IS the contract, so this is not an opinion to
    grade (like the old equivalence essay-check) but a containment proof:
    every skeleton trigger, condition and action still appears, unchanged.
    """
    errors: list[str] = []
    found_triggers = config.get("triggers") or []
    for trigger in skeleton.get("triggers") or []:
        if trigger not in found_triggers:
            described = trigger.get("entity_id") or trigger.get("device_id") or "?"
            errors.append(
                f"the demonstrated trigger {described} was altered or dropped — "
                "triggers are copied from the demonstration, not authored"
            )
    found_conditions = config.get("conditions") or []
    for condition in skeleton.get("conditions") or []:
        if condition not in found_conditions:
            errors.append("a condition of the demonstrated build was altered or dropped")
    found_actions = config.get("actions") or []
    for action in skeleton.get("actions") or []:
        if action not in found_actions:
            errors.append(
                "a demonstrated action was altered or dropped — the demonstration "
                "must replay exactly as taught"
            )
    return errors
