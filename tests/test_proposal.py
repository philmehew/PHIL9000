"""Tests for the shared proposal-evidence bridge (plan decisions E1/E2).

Refactor 1.2 re-expressed the cross-origin parity invariant through the
LIVE dedup functions (``evidence_trigger_key`` vs ``behaviour_trigger_key``,
the pair the nightly actually runs) instead of the aspirational tight
``evidence_signature`` bridge, which nothing in production ever called.
"""

from __future__ import annotations

from datetime import time

from custom_components.phil9000.analyser import (
    behaviour_trigger_key,
    evidence_trigger_key,
)
from custom_components.phil9000.models import (
    Behaviour,
    BehaviourStatus,
    BehaviourStep,
)
from custom_components.phil9000.proposal import (
    pattern_evidence_from_recording_demo,
)
from custom_components.phil9000.recording import ANY_CHANGE

OFFICE = "binary_sensor.office_presence"
KITCHEN = "binary_sensor.kitchen_presence"
BUTTON = "input_button.helper"


def _pattern() -> Behaviour:
    return Behaviour(
        id="p1",
        name="End of work day",
        description="office empty then kitchen",
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=120),
        ],
        weekdays={1, 2, 3, 4, 5},
        time_start=time(17),
        time_end=time(18),
        occurrences=21,
        status=BehaviourStatus.CANDIDATE,
    )


def _recording_demo() -> dict:
    """The stored demo of a created recorded automation (same chain as the
    pattern above: office off, kitchen on)."""
    return {
        "triggers": [
            {"entity_id": OFFICE, "to_state": "off"},
            {"entity_id": KITCHEN, "to_state": "on"},
        ],
        "actions": [],
        "notes": "desk power down",
    }


def test_demo_and_pattern_dedup_on_triggers() -> None:
    """Cross-origin parity (decision E2), the way production enforces it:
    the nightly builds reserved keys from a created recording's stored demo
    (analysis) and matches nightly candidates against them — schedule-
    agnostic, so a shift in the model's guessed window still matches."""
    demo = pattern_evidence_from_recording_demo(_recording_demo())
    assert demo is not None
    assert demo.origin == "recorded"
    assert evidence_trigger_key(demo) == behaviour_trigger_key(_pattern())


def test_press_demo_normalises_to_any_change() -> None:
    """A press capture stores its timestamp; the rebuilt demo must normalise
    it to any-change exactly as the prompt and compiler treat presses, so a
    demo and a pattern learned from the same presses share one key."""
    demo = pattern_evidence_from_recording_demo(
        {"triggers": [{"entity_id": BUTTON, "to_state": "2026-11-25T18:00:30+00:00"}]}
    )
    assert demo is not None
    assert demo.triggers[0].to_state == ANY_CHANGE


def test_learned_rows_have_no_recording_demo() -> None:
    """A ``kind: pattern`` row carries no demonstrated trigger list — the
    demo bridge returns None so its chain is reserved from the pattern side
    instead (analysis reads r.demo_dict["pattern"])."""
    assert pattern_evidence_from_recording_demo({"kind": "pattern", "pattern": {}}) is None
    assert pattern_evidence_from_recording_demo({}) is None
    assert pattern_evidence_from_recording_demo({"triggers": "nonsense"}) is None
