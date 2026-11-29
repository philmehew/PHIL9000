"""Tests for the shared proposal-evidence bridge (plan decisions E1/E2)."""

from __future__ import annotations

from datetime import UTC, datetime, time

from custom_components.phil9000.analyser import (
    behaviour_signature,
    evidence_signature,
    evidence_trigger_key,
)
from custom_components.phil9000.models import (
    Behaviour,
    BehaviourStatus,
    BehaviourStep,
    Proposal,
)
from custom_components.phil9000.proposal import (
    pattern_evidence_from_behaviour,
    pattern_evidence_from_recording,
)
from custom_components.phil9000.recording import ANY_CHANGE, RecordingSession

OFFICE = "binary_sensor.office_presence"
KITCHEN = "binary_sensor.kitchen_presence"
BUTTON = "input_button.helper"
DESK = "switch.phil_s_desk"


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


# -- from a learned pattern -------------------------------------------------


def test_pattern_evidence_carries_the_schedule() -> None:
    evidence = pattern_evidence_from_behaviour(_pattern())
    assert evidence.origin == "learned"
    assert [s.entity_id for s in evidence.triggers] == [OFFICE, KITCHEN]
    assert evidence.weekdays == {1, 2, 3, 4, 5}
    assert evidence.time_start == time(17)
    assert evidence.occurrences == 21
    assert evidence.notes == "office empty then kitchen"


def test_materialised_recording_row_is_tagged_recorded() -> None:
    """A ``rec-`` id is a demonstration that survived as a row, not a pattern."""
    behaviour = _pattern()
    behaviour.id = "rec-abc123"
    assert pattern_evidence_from_behaviour(behaviour).origin == "recorded"


# -- from a recorded demonstration ------------------------------------------


def test_recording_evidence_normalises_presses_and_actions() -> None:
    session = RecordingSession()
    session.set_mode("trigger")
    session.capture("trigger", OFFICE, "on", "off", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    session.capture(
        "trigger",
        BUTTON,
        None,
        "2026-11-25T18:00:30+00:00",  # press timestamp: never recurs
        datetime(2026, 11, 25, 18, 0, 30, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture("action", DESK, "off", "on", datetime(2026, 11, 25, 18, 1, tzinfo=UTC))
    session.notes = "desk power down"

    evidence = pattern_evidence_from_recording(session)
    assert evidence.origin == "recorded"
    # the press is stored as any-change, like the prompt and compiler treat it
    assert evidence.triggers[1].to_state == ANY_CHANGE
    assert evidence.triggers[0].to_state == "off"
    # the demonstrated action is reduced to a replayable service call
    assert evidence.actions[0].domain == "switch"
    assert evidence.actions[0].service == "turn_on"
    # a single demo carries no inferred schedule or occurrence history
    assert evidence.weekdays == set()
    assert evidence.time_start is None
    assert evidence.occurrences == 0
    assert evidence.notes == "desk power down"


# -- one signature space for both origins (E2) ------------------------------


def test_evidence_signature_is_the_behaviour_signature() -> None:
    """A learned row's evidence hashes exactly like the pattern it came from."""
    behaviour = _pattern()
    assert evidence_signature(pattern_evidence_from_behaviour(behaviour)) == behaviour_signature(
        behaviour
    )


def test_demo_and_pattern_dedup_on_triggers() -> None:
    """Same triggers dedup loosely always; tightly once the schedule matches."""
    learned = pattern_evidence_from_behaviour(_pattern())

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture("trigger", OFFICE, "on", "off", datetime(2026, 11, 25, 17, 31, tzinfo=UTC))
    session.capture("trigger", KITCHEN, "off", "on", datetime(2026, 11, 25, 17, 33, tzinfo=UTC))
    demo = pattern_evidence_from_recording(session)

    # the loose key ignores gaps and schedule: near-duplicates collapse
    assert evidence_trigger_key(learned) == evidence_trigger_key(demo)
    # the tight key does not: a demo without a schedule is not yet a duplicate
    assert evidence_signature(learned) != evidence_signature(demo)

    # give the demo the same schedule and the two share one tight signature
    demo.weekdays = set(learned.weekdays)
    demo.time_start = learned.time_start
    demo.time_end = learned.time_end
    assert evidence_signature(learned) == evidence_signature(demo)


# -- Proposal envelope ------------------------------------------------------


def test_proposal_round_trips_through_dict() -> None:
    evidence = pattern_evidence_from_behaviour(_pattern())
    proposal = Proposal(
        id="",
        origin="learned",
        evidence=evidence,
        name="End of work day",
        draft={"triggers": [{"platform": "state"}]},
        authored_by="deterministic (fallback)",
    )
    assert proposal.id  # minted when blank
    restored = Proposal.from_dict(proposal.to_dict())
    assert restored.id == proposal.id
    assert restored.origin == "learned"
    assert restored.draft == proposal.draft
    assert restored.authored_by == "deterministic (fallback)"
    assert restored.evidence.time_start == time(17)
    assert restored.evidence.triggers[0].entity_id == OFFICE
