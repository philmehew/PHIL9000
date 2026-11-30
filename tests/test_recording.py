"""Unit tests for the pure recording module: session, prompts, guardrails."""

from __future__ import annotations

import json
from datetime import UTC, datetime, time

import pytest

from custom_components.phil9000 import recording
from custom_components.phil9000.analyser import LLM_JSON_OUTPUT_RULE
from custom_components.phil9000.models import (
    Behaviour,
    BehaviourAction,
    BehaviourStatus,
    BehaviourStep,
)
from custom_components.phil9000.proposal import pattern_evidence_from_recording_demo
from custom_components.phil9000.recording import (
    RecordingSession,
    build_behaviour_refine_prompt,
    is_actionable_capture,
    parse_automation_reply,
    refine_session_from_behaviour,
    state_to_action,
    suggest_native_name,
    summarise_automation,
)

MOTION = "binary_sensor.office_motion"
DESK = "switch.phil_s_desk"
LAMP = "light.desk_lamp"


def _session() -> RecordingSession:
    """A session with one demonstration: motion on, then the desk switched on."""
    session = RecordingSession()
    session.set_mode("trigger")
    session.capture("trigger", MOTION, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    session.capture(
        "trigger",
        "sensor.workbench_power",
        "low",
        "high",
        datetime(2026, 11, 25, 18, 1, 30, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture("action", DESK, "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    session.notes = "weekdays only"
    return session


# -- session model ---------------------------------------------------------


def test_summary_renders_choose_branch_labels() -> None:
    """Toggle automations read as 'when paused → …', not 'when a condition'."""
    summary = summarise_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "media_player.tv", "to": "paused"}],
            "actions": [
                {
                    "choose": [
                        {
                            "conditions": [
                                {
                                    "condition": "template",
                                    "value_template": "{{ trigger.to_state.state == 'paused' }}",
                                }
                            ],
                            "sequence": [
                                {"action": "light.turn_on", "target": {"entity_id": "light.den"}}
                            ],
                        },
                        {
                            "conditions": [
                                {
                                    "condition": "template",
                                    "value_template": "{{ states('sensor.x')|int > 3 }}",
                                }
                            ],
                            "sequence": [
                                {"action": "light.turn_off", "target": {"entity_id": "light.den"}}
                            ],
                        },
                    ]
                }
            ],
        }
    )
    assert "when paused → light.turn_on light.den" in summary
    assert "when a condition → light.turn_off light.den" in summary


def test_summary_renders_string_shorthand_conditions() -> None:
    """Live v0.15.1 bug: the model wrote `conditions: "{{ ... }}"` (a bare
    string — valid HA) and the summary iterated its CHARACTERS, producing
    forty “a condition” labels. One string is one condition."""
    summary = summarise_automation(
        {
            "triggers": [{"platform": "state", "entity_id": "media_player.tv", "to": "paused"}],
            "actions": [
                {
                    "choose": [
                        {
                            "conditions": "{{ trigger.to_state.state == 'paused' }}",
                            "sequence": [
                                {"action": "light.turn_on", "target": {"entity_id": "light.den"}}
                            ],
                        },
                        {
                            "conditions": "{{ some_unreadable_thing }}",
                            "sequence": [
                                {"action": "light.turn_off", "target": {"entity_id": "light.den"}}
                            ],
                        },
                    ]
                }
            ],
        }
    )
    assert "when paused → light.turn_on light.den" in summary
    assert "when a condition → light.turn_off light.den" in summary


def test_summary_resolves_direct_build_trigger_ids() -> None:
    summary = summarise_automation(
        {
            "triggers": [
                {"platform": "state", "entity_id": "media_player.tv", "to": "paused", "id": "t1"}
            ],
            "actions": [
                {
                    "choose": [
                        {
                            "conditions": [
                                {
                                    "condition": "template",
                                    "value_template": "{{ trigger.id == 't1' }}",
                                }
                            ],
                            "sequence": [
                                {"action": "light.turn_on", "target": {"entity_id": "light.den"}}
                            ],
                        }
                    ]
                }
            ],
        }
    )
    assert "when media_player.tv paused → light.turn_on light.den" in summary


def test_set_mode_validates_and_stamps_start() -> None:
    session = RecordingSession()
    assert session.mode is None and session.started_at is None
    session.set_mode("trigger")
    assert session.mode == "trigger"
    assert session.started_at is not None
    session.set_mode("action")  # switching keeps the original start
    assert session.mode == "action"
    session.set_mode("off")
    assert session.mode is None
    with pytest.raises(ValueError):
        session.set_mode("everything")


def test_capture_appends_and_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recording, "MAX_ITEMS_PER_MODE", 3)
    session = RecordingSession()
    for index in range(5):
        session.capture(
            "trigger", f"sensor.s{index}", "off", "on", datetime(2026, 11, 25, tzinfo=UTC)
        )
    assert [i.entity_id for i in session.triggers] == ["sensor.s2", "sensor.s3", "sensor.s4"]
    # the action bucket is independent
    session.capture("action", DESK, "off", "on", datetime(2026, 11, 25, tzinfo=UTC))
    assert len(session.actions) == 1


def test_remove_by_item_id() -> None:
    session = _session()
    item_id = session.triggers[0].item_id
    assert session.remove("trigger", item_id) is True
    assert [i.entity_id for i in session.triggers] == ["sensor.workbench_power"]
    assert session.remove("trigger", "nope") is False


def test_unknown_kind_is_refused_not_misfiled() -> None:
    """F10 regression: capture/remove/clear_kind took any string and filed
    everything that was not "trigger" into ACTIONS — a typo (or a future
    mode) became silent fake demonstrated actions. Now they raise, mirroring
    set_mode's guard."""
    session = RecordingSession()
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    for bad in ("triger", "actions", "", "mode"):
        with pytest.raises(ValueError, match="unknown capture kind"):
            session.capture(bad, MOTION, "off", "on", at)
        with pytest.raises(ValueError, match="unknown capture kind"):
            session.remove(bad, "nope")
        with pytest.raises(ValueError, match="unknown capture kind"):
            session.clear_kind(bad)
    assert session.triggers == [] and session.actions == []


def test_holds_work_is_idle_or_exactly_the_current_proposal() -> None:
    """F5 regression: both refine passes share one guard. Idle is refineable,
    so is a session whose only content is THIS item's parked proposal
    (re-refine); anything else is work the user must create or discard."""
    session = RecordingSession()
    assert session.holds_work("nat-1") is False

    session.proposal = {"native": True, "automation_id": "nat-1"}
    session.proposal_id = "nat-1"
    assert session.holds_work("nat-1") is False  # re-refine of the same item
    assert session.holds_work("nat-2") is True  # someone else's parked revision

    # A restored legacy native proposal may carry its id only inside the dict.
    session.proposal_id = None
    assert session.holds_work("nat-1") is False
    assert session.holds_work("nat-2") is True

    # Unsaved capture work outranks even a matching proposal — and the old
    # native check's dead trailing clause (a non-native proposal holding work
    # regardless of id) is gone: same-id parking stays refineable.
    session.proposal_id = "nat-1"
    session.set_mode("trigger")
    assert session.holds_work("nat-1") is True
    session.set_mode(None)
    session.capture("trigger", MOTION, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    assert session.holds_work("nat-1") is True
    session.triggers.clear()
    session.notes = "dim them"
    assert session.holds_work("nat-1") is True
    session.notes = ""


def test_round_trip_preserves_the_session() -> None:
    session = _session()
    session.proposal = {"name": "Work starts", "steps": [], "actions": []}
    restored = RecordingSession.from_dict(json.loads(json.dumps(session.to_dict())))
    assert restored.mode == session.mode
    assert [(i.entity_id, i.from_state, i.to_state) for i in restored.triggers] == [
        (i.entity_id, i.from_state, i.to_state) for i in session.triggers
    ]
    assert [i.item_id for i in restored.triggers] == [i.item_id for i in session.triggers]
    assert restored.notes == "weekdays only"
    assert restored.proposal == session.proposal
    assert restored.started_at == session.started_at


def test_from_dict_skips_rows_missing_required_keys() -> None:
    """Review #4 F3 regression: a row passing the entity_id/at guard but
    missing a key from_dict reads DIRECTLY (``to_state``) raised KeyError —
    outside the (TypeError, ValueError) catch, out of the whole store load,
    so one hand-edited line took down the integration at startup instead of
    losing one capture. Unreadable rows must skip."""
    restored = RecordingSession.from_dict(
        {
            "triggers": [
                {"entity_id": MOTION, "at": "2026-11-29T17:00:00+00:00"},  # no to_state
                {"entity_id": MOTION, "to_state": "on", "at": "2026-11-29T17:05:00+00:00"},
            ],
            "actions": [
                {"entity_id": "light.kitchen", "to_state": "on", "at": "nonsense"},
            ],
        }
    )
    assert [i.entity_id for i in restored.triggers] == [MOTION]
    assert restored.triggers[0].to_state == "on"
    assert restored.actions == []


def test_from_dict_is_lenient() -> None:
    restored = RecordingSession.from_dict(
        {
            "mode": "bogus",  # unknown mode -> disarmed, not a crash
            "triggers": [{"entity_id": MOTION}, {"nope": 1}],  # rows without `at` skipped
            "actions": "not a list",
            "notes": 42,
            "proposal": ["nope"],  # only dicts are proposals
            # Legacy key from a pre-v0.17 recording.yaml: unknown fields are
            # ignored on load (the conversation feature was never wired in).
            "conversation": [{"role": "wizard", "text": "?"}],
            "started_at": "nonsense",
        }
    )
    assert restored.mode is None
    assert restored.triggers == []
    assert restored.actions == []
    assert restored.notes == "42"
    assert restored.proposal is None
    assert not hasattr(restored, "conversation")
    assert restored.started_at is None


def test_load_keeps_newest_captures_when_over_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """F2 regression: a session persisted over the cap reloads with its NEWEST
    rows, not the oldest — the ones the user just demonstrated."""
    monkeypatch.setattr(recording, "MAX_ITEMS_PER_MODE", 3)
    raw = {
        "triggers": [
            {
                "entity_id": f"sensor.s{index}",
                "from_state": "off",
                "to_state": "on",
                "at": "2026-11-29T17:0" + str(index) + ":00+00:00",
            }
            for index in range(5)
        ]
    }
    restored = RecordingSession.from_dict(raw)
    assert [i.entity_id for i in restored.triggers] == ["sensor.s2", "sensor.s3", "sensor.s4"]


def test_from_dict_coerces_naive_timestamps_to_utc() -> None:
    """F3 regression: a hand-edited/legacy row with an offset-less timestamp
    loads as UTC-aware (so astimezone / comparisons downstream never raise)."""
    restored = RecordingSession.from_dict(
        {
            "started_at": "2026-11-29T17:00:00",  # naive
            "triggers": [
                {
                    "entity_id": MOTION,
                    "from_state": "off",
                    "to_state": "on",
                    "at": "2026-11-29T17:30:00",  # naive, no offset
                }
            ],
        }
    )
    assert restored.started_at is not None and restored.started_at.tzinfo is UTC
    assert restored.triggers[0].at.tzinfo is UTC
    # re-serialising (to_dict calls .astimezone(UTC)) no longer raises on it.
    assert restored.triggers[0].to_dict()["at"].endswith("+00:00")


def test_clear_discards_everything() -> None:
    session = _session()
    session.clear()
    assert session.mode is None
    assert session.triggers == [] and session.actions == []
    assert session.notes == ""
    assert session.proposal is None and session.proposal_id is None
    assert session.started_at is None


# -- prompts ----------------------------------------------------------------


def _created_recording() -> Behaviour:
    """A CONFIRMED automation the user created from a demonstration."""
    return Behaviour(
        id="rec-abc123",
        name="Front Room TV Pause Light",
        description="Turn the big light on when the TV pauses.",
        steps=[
            BehaviourStep(entity_id="media_player.tv", to_state="paused", max_gap_seconds=300),
            BehaviourStep(entity_id="media_player.tv", to_state="playing", max_gap_seconds=600),
        ],
        actions=[BehaviourAction(domain="light", service="turn_on", entity_id="light.big")],
        weekdays={6, 7},
        time_start=time(19, 0),
        confidence=1.0,
        status=BehaviourStatus.CONFIRMED,
        cooldown_seconds=3600,
    )


def test_behaviour_refine_prompt_shows_definition_and_request() -> None:
    """Refining a created automation: the model sees the behaviour itself."""
    prompt = build_behaviour_refine_prompt(_created_recording(), "also dim the lamp")
    assert prompt.startswith(LLM_JSON_OUTPUT_RULE)
    assert '"media_player.tv"' in prompt
    assert '"to_state": "paused"' in prompt
    assert '"service": "turn_on"' in prompt  # the existing actions are context too
    assert "also dim the lamp" in prompt


def test_refine_session_guardrails_follow_the_behaviour() -> None:
    """The behaviour's own steps/actions play the demonstration's role."""
    session = refine_session_from_behaviour(_created_recording())
    good = parse_automation_reply(
        json.dumps(
            {
                "name": "Front Room TV Pause Light",
                "steps": [
                    {"entity_id": "media_player.tv", "to_state": "paused", "max_gap_seconds": 300}
                ],
                "actions": [{"domain": "light", "service": "turn_off", "entity_id": "light.big"}],
            }
        ),
        session,
    )
    assert good is not None and good.proposal is not None
    # An entity the automation never had is refused for steps…
    stray = parse_automation_reply(
        json.dumps(
            {
                "name": "X",
                "steps": [
                    {"entity_id": "media_player.stray", "to_state": "on", "max_gap_seconds": 300}
                ],
                "actions": [],
            }
        ),
        session,
    )
    assert stray is not None and stray.proposal is None


# -- native (HA automation) helpers ----------------------------------------------


def test_native_prompt_carries_whitelist_suggested_calls_and_choose_example() -> None:
    from custom_components.phil9000.recording import build_native_recording_prompt

    prompt = build_native_recording_prompt(_session(), allowed_entities={MOTION, DESK})
    assert prompt.startswith("CRITICAL OUTPUT RULE")
    assert f"- {MOTION}" in prompt and f"- {DESK}" in prompt
    assert "suggested: action:" in prompt  # recorded actions carry their
    # deterministic service calls
    assert "media_player.tv" in prompt or "choose" in prompt  # worked example


def test_extract_automation_yaml_handles_fence_and_bare() -> None:
    from custom_components.phil9000.recording import extract_automation_yaml

    fenced = extract_automation_yaml(
        "```yaml\ntriggers:\n  - platform: state\n"
        "    entity_id: light.a\nactions:\n  - action: light.turn_on\n```"
    )
    assert fenced and fenced["actions"][0]["action"] == "light.turn_on"
    bare = extract_automation_yaml(
        "triggers:\n  - platform: state\n    entity_id: light.a\nactions:\n  - delay: 5"
    )
    assert bare and bare["triggers"][0]["entity_id"] == "light.a"
    assert extract_automation_yaml("I have analysed the demonstration carefully.") is None
    assert extract_automation_yaml("") is None


def test_summarise_automation_zero_threshold_and_null_event_data() -> None:
    """Review #5 F4: truthiness bugs in the trigger summary — "above: 0" is
    a real threshold but falsy, so the edge vanished; and an "event_data:"
    key with no value loads as None, which crashed the render outright."""
    lines = summarise_automation(
        {
            "triggers": [
                {"platform": "numeric_state", "entity_id": "sensor.lux", "above": 0},
                {"platform": "numeric_state", "entity_id": "sensor.temp", "below": 5},
                {"platform": "event", "entity_id": "event.button", "event_data": None},
            ],
            "actions": [],
        }
    )
    assert any("sensor.lux above 0" in line for line in lines)
    assert any("sensor.temp below 5" in line for line in lines)
    assert any("event.button fires" in line for line in lines)  # no crash, no type


def test_summarise_automation_renders_choose_branches() -> None:
    from custom_components.phil9000.recording import summarise_automation

    config = {
        "triggers": [
            {"platform": "state", "entity_id": "media_player.tv", "to": "paused"},
            {"platform": "state", "entity_id": "media_player.tv", "to": "playing"},
        ],
        "actions": [
            {
                "choose": [
                    {
                        "conditions": [
                            {
                                "condition": "state",
                                "entity_id": "media_player.tv",
                                "state": "paused",
                            }
                        ],
                        "sequence": [
                            {"action": "light.turn_on", "target": {"entity_id": "light.big"}}
                        ],
                    },
                    {
                        "conditions": [
                            {
                                "condition": "state",
                                "entity_id": "media_player.tv",
                                "state": "playing",
                            }
                        ],
                        "sequence": [
                            {"action": "light.turn_off", "target": {"entity_id": "light.big"}}
                        ],
                    },
                ]
            }
        ],
        "conditions": [{"condition": "time", "after": "19:00:00", "weekday": [1, 2, 3]}],
    }
    lines = summarise_automation(config)
    assert lines[0] == "when media_player.tv changes to paused"
    assert any("when media_player.tv is paused → light.turn_on light.big" in line for line in lines)
    assert any(
        "when media_player.tv is playing → light.turn_off light.big" in line for line in lines
    )
    assert any(line.startswith("only after 19:00:00") for line in lines)


def test_direct_native_build_pairs_a_toggle_demo() -> None:
    """Pause→light on, resume→light off becomes ONE choose automation."""
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger", "media_player.tv", "playing", "paused", datetime(2026, 11, 28, 19, 0, tzinfo=UTC)
    )
    session.set_mode("action")
    session.capture(
        "action", "light.big", "off", "on", datetime(2026, 11, 28, 19, 0, 5, tzinfo=UTC)
    )
    session.set_mode("trigger")
    session.capture(
        "trigger", "media_player.tv", "paused", "playing", datetime(2026, 11, 28, 19, 1, tzinfo=UTC)
    )
    session.set_mode("action")
    session.capture(
        "action", "light.big", "on", "off", datetime(2026, 11, 28, 19, 1, 5, tzinfo=UTC)
    )

    config = direct_native_automation(session)
    assert len(config["triggers"]) == 2
    assert config["triggers"][0]["to"] == "paused"
    choose = config["actions"][0]["choose"]
    assert len(choose) == 2
    assert choose[0]["conditions"][0]["state"] == "paused"
    assert choose[0]["sequence"][0]["action"] == "light.turn_on"
    # Branches stay distinguishable even for any-change (press) captures.
    assert config["triggers"][0]["id"] == "t1"


# -- reply parsing -------------------------------------------------------------


def _reply(**overrides) -> str:  # noqa: ANN001
    payload = {
        "name": "Desk work start",
        "description": "Motion and power at the bench mean Phil starts work.",
        "steps": [
            {"entity_id": MOTION, "to_state": "on"},
            {"entity_id": "sensor.workbench_power", "to_state": "high", "max_gap_seconds": 240},
        ],
        "actions": [
            {"domain": "switch", "service": "turn_on", "entity_id": DESK, "data": {}},
        ],
        "reply": "Turns the desk on when you start work.",
    }
    payload.update(overrides)
    return f"```json\n{json.dumps(payload)}\n```"


def test_parse_valid_reply_normalises_the_proposal() -> None:
    result = parse_automation_reply(_reply(), _session())
    assert result is not None and result.proposal is not None
    proposal = result.proposal
    assert proposal["name"] == "Desk work start"
    assert [s["entity_id"] for s in proposal["steps"]] == [MOTION, "sensor.workbench_power"]
    assert proposal["steps"][0]["max_gap_seconds"] == 300  # default filled
    assert proposal["cooldown_seconds"] == 3600
    assert proposal["actions"][0]["service"] == "turn_on"
    assert result.dropped == []


def test_parse_rejects_non_json() -> None:
    assert parse_automation_reply("The user seems to start work.", _session()) is None


def test_hallucinated_step_entity_is_dropped_with_reason() -> None:
    reply = _reply(
        steps=[
            {"entity_id": MOTION, "to_state": "on"},
            {"entity_id": "light.chandelier", "to_state": "on"},
        ]
    )
    result = parse_automation_reply(reply, _session())
    assert result is not None and result.proposal is not None
    assert [s["entity_id"] for s in result.proposal["steps"]] == [MOTION]
    assert any("light.chandelier" in what and "not recorded" in why for what, why in result.dropped)


def test_proposal_with_no_usable_steps_is_rejected() -> None:
    result = parse_automation_reply(
        _reply(steps=[{"entity_id": "light.x", "to_state": "on"}]), _session()
    )
    assert result is not None
    assert result.proposal is None  # nothing detectable survives
    assert any(what == "<whole proposal>" for what, _ in result.dropped)


def test_step_state_mismatch_is_a_warning_not_a_drop() -> None:
    result = parse_automation_reply(
        _reply(steps=[{"entity_id": MOTION, "to_state": "off"}]), _session()
    )
    assert result is not None and result.proposal is not None
    assert result.proposal["steps"][0]["to_state"] == "off"
    assert any("differs from the recorded state" in warning for warning in result.warnings)


def test_clamped_values_surface_as_warnings() -> None:
    """The guardrails clamp silent-ish: a refine that asks for a 10-second
    cooldown stores 30 — the log must say so, or the model's reply lies."""
    result = parse_automation_reply(
        _reply(
            steps=[{"entity_id": MOTION, "to_state": "on", "max_gap_seconds": 2}],
            cooldown_seconds=10,
        ),
        _session(),
    )
    assert result is not None and result.proposal is not None
    assert result.proposal["cooldown_seconds"] == 30
    assert result.proposal["steps"][0]["max_gap_seconds"] == 5
    assert any(
        "cooldown_seconds 10" in warning and "kept 30" in warning for warning in result.warnings
    )
    assert any(f"step {MOTION}" in warning and "kept 5" in warning for warning in result.warnings)
    # In-range values stay silent.
    clean = parse_automation_reply(
        _reply(steps=[{"entity_id": MOTION, "to_state": "on"}], cooldown_seconds=3600),
        _session(),
    )
    assert clean is not None and clean.proposal is not None
    assert clean.warnings == []


def test_reply_is_grounded_in_the_stored_definition() -> None:
    """The reply travels as the word of record (recording card, notes, log
    quotes): it must detail the automation AS STORED — the model's "I set
    the cooldown to 10 seconds" is a claim about the request, which the
    guardrails corrected to 30."""
    result = parse_automation_reply(
        _reply(
            steps=[{"entity_id": MOTION, "to_state": "on", "max_gap_seconds": 2}],
            cooldown_seconds=10,
            reply="I have updated the cooldown period to 10 seconds.",
        ),
        _session(),
    )
    assert result is not None and result.proposal is not None
    grounded = result.proposal["reply"]
    assert grounded.startswith("I have updated the cooldown period to 10 seconds. [actual:")
    assert "cooldown_seconds 10" in grounded and "kept 30" in grounded
    assert "max_gap_seconds 2" in grounded and "kept 5" in grounded
    # A refused extra entity lands in the grounding too — the reply may not
    # claim it.
    refused = parse_automation_reply(
        _reply(
            steps=[
                {"entity_id": MOTION, "to_state": "on"},
                {"entity_id": "light.x", "to_state": "on"},
            ],
            reply="I added the chandelier step.",
        ),
        _session(),
    )
    assert refused is not None and refused.proposal is not None
    assert "light.x" in refused.proposal["reply"] and "dropped" in refused.proposal["reply"]
    assert refused.proposal["reply"].startswith("I added the chandelier step.")
    # A clean reply passes through untouched.
    clean = parse_automation_reply(_reply(), _session())
    assert clean is not None and clean.proposal is not None
    assert clean.proposal["reply"].startswith("Turns the desk on")
    assert "[actual:" not in clean.proposal["reply"]


def test_action_validation() -> None:
    result = parse_automation_reply(
        _reply(
            actions=[
                {"domain": "light", "service": "turn_on", "entity_id": "just-a-name", "data": {}},
                {"domain": "Light", "service": "turn_on"},
                {"domain": "lock", "service": "lock", "entity_id": "lock.front", "data": {}},
                {"domain": "light", "service": "turn_on", "entity_id": LAMP, "data": "nope"},
            ]
        ),
        _session(),
    )
    assert result is not None
    assert result is not None and result.proposal is not None
    actions = result.proposal["actions"]
    # "Light" is normalised to light.turn_on (entity optional); the malformed
    # entity id and the string `data` are dropped.
    assert [f"{a['domain']}.{a['service']}" for a in actions] == ["light.turn_on", "lock.lock"]
    assert len(result.dropped) == 2
    # a notes-driven action on an unrecorded entity is kept with a warning
    result = parse_automation_reply(
        _reply(actions=[{"domain": "lock", "service": "lock", "entity_id": "lock.front"}]),
        _session(),
    )
    assert result is not None and result.proposal is not None
    assert len(result.proposal["actions"]) == 1
    assert any("lock.front" in warning for warning in result.warnings)


def test_time_window_both_or_neither_and_gaps_clamped() -> None:
    result = parse_automation_reply(
        _reply(time_start="21:30", time_end="nonsense", weekdays=[0, 1, 8, 5, 3]),
        _session(),
    )
    assert result is not None and result.proposal is not None
    proposal = result.proposal
    assert proposal["time_start"] is None and proposal["time_end"] is None
    assert proposal["weekdays"] == [1, 3, 5]
    result = parse_automation_reply(
        _reply(steps=[{"entity_id": MOTION, "to_state": "on", "max_gap_seconds": 10**9}]),
        _session(),
    )
    assert result is not None and result.proposal is not None
    assert result.proposal["steps"][0]["max_gap_seconds"] == 86400


def test_full_time_window_is_kept_as_hhmm() -> None:
    result = parse_automation_reply(_reply(time_start="21:30:15", time_end="06:00"), _session())
    assert result is not None and result.proposal is not None
    assert result.proposal["time_start"] == "21:30"
    assert result.proposal["time_end"] == "06:00"


# -- creating the behaviour ------------------------------------------------


def test_state_to_action_mappings() -> None:
    for entity_id, to_state, service in [
        ("light.x", "on", "turn_on"),
        ("switch.x", "off", "turn_off"),
        ("cover.x", "closed", "close_cover"),
        ("media_player.x", "playing", "media_play"),
    ]:
        action = state_to_action(entity_id, to_state)
        assert action is not None and action.service == service
    assert state_to_action("input_select.x", "movie") is None


def test_direct_native_build_replays_the_demonstration() -> None:
    from custom_components.phil9000.recording import direct_native_automation

    session = _session()
    config = direct_native_automation(session)
    # every captured trigger becomes a state trigger, in order
    assert [t["entity_id"] for t in config["triggers"]] == [MOTION, "sensor.workbench_power"]
    assert any(a.get("action") == "switch.turn_on" for a in config["actions"])


def test_direct_native_build_refuses_an_unreplayable_demo() -> None:
    from custom_components.phil9000.recording import direct_native_automation

    session = _session()
    session.actions = []
    session.capture(
        "action",
        "input_select.mode",
        "idle",
        "movie",  # no mechanical service turns an input_select to "movie"
        datetime(2026, 11, 25, 18, 2, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="no actions"):
        direct_native_automation(session)

    with pytest.raises(ValueError, match="no triggers"):
        direct_native_automation(RecordingSession())


# -- any-change steps (input_button helpers, change-only sensors) --------------

PRESS = "input_button.movie_mode"
PRESS_AT = "2026-11-25T18:00:00+00:00"


def _press_session() -> RecordingSession:
    """A demonstration driven by a helper button: its state is the press time."""
    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        PRESS,
        "2026-11-25T17:00:00+00:00",
        PRESS_AT,
        datetime(2026, 11, 25, 18, 0, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture("action", DESK, "off", "on", datetime(2026, 11, 25, 18, 0, 20, tzinfo=UTC))
    return session


def test_timestamp_to_state_looks_like_a_timestamp() -> None:
    from custom_components.phil9000.recording import _looks_like_timestamp

    assert _looks_like_timestamp(PRESS_AT)
    assert not _looks_like_timestamp("on")
    assert not _looks_like_timestamp("22.5")
    assert not _looks_like_timestamp("")


def test_parser_accepts_explicit_any_change_step() -> None:
    result = parse_automation_reply(
        _reply(steps=[{"entity_id": PRESS, "to_state": "*"}]), _press_session()
    )
    assert result is not None and result.proposal is not None
    assert result.proposal["steps"][0]["to_state"] == "*"
    assert result.warnings == []  # explicit any-change is exactly right


def test_parser_forces_press_timestamps_to_any_change() -> None:
    # A model echoing the captured timestamp could never match a future press.
    session = _press_session()  # recorded trigger state is PRESS_AT (a timestamp)
    result = parse_automation_reply(
        _reply(steps=[{"entity_id": PRESS, "to_state": PRESS_AT}]), session
    )
    assert result is not None and result.proposal is not None
    assert result.proposal["steps"][0]["to_state"] == "*"
    assert any("any-change" in w for w in result.warnings)


def test_press_timestamp_becomes_any_change_in_evidence() -> None:
    # refactor 1.2: the demo rebuild (the live evidence path the nightly reads
    # from the registry) normalises a stored press timestamp to any-change.
    demo = pattern_evidence_from_recording_demo(
        {"triggers": [{"entity_id": PRESS, "to_state": PRESS_AT}]}
    )
    assert demo is not None
    assert demo.triggers[0].entity_id == PRESS
    assert demo.triggers[0].to_state == "*"  # a press timestamp never recurs exactly


def test_input_button_action_maps_to_press() -> None:
    action = state_to_action(PRESS, PRESS_AT)
    assert action is not None and action.service == "press"


# -- event-entity captures (buttons, remotes) ---------------------------------


def _press_event_session() -> RecordingSession:
    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.bedside_button",
        None,  # a firing has no previous state
        "toggle",
        datetime(2026, 11, 25, 22, 0, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture("action", DESK, "off", "on", datetime(2026, 11, 25, 22, 0, 10, tzinfo=UTC))
    return session


def test_press_steps_stay_exact_not_wildcards() -> None:
    # Event types repeat by design: "toggle" is the right to_state forever.
    demo = pattern_evidence_from_recording_demo(
        {"triggers": [{"entity_id": "event.bedside_button", "to_state": "toggle"}]}
    )
    assert demo is not None
    assert demo.triggers[0].entity_id == "event.bedside_button"
    assert demo.triggers[0].to_state == "toggle"


def test_parser_keeps_exact_event_types() -> None:
    result = parse_automation_reply(
        _reply(steps=[{"entity_id": "event.bedside_button", "to_state": "toggle"}]),
        _press_event_session(),
    )
    assert result is not None and result.proposal is not None
    assert result.proposal["steps"][0]["to_state"] == "toggle"
    assert result.warnings == []


# -- action-capture domain rule (sensors are not demonstrations) ------------


def test_sensing_domains_are_never_actionable() -> None:
    for entity_id in [
        "sensor.workbench_power",
        "binary_sensor.office_motion",  # presence/motion chatter during a demo
        "device_tracker.phone",
        "person.gemma",
        "event.front_room_remote_action",  # presses are triggers, not actions
        "sun.sun",
        "update.home_assistant",
        "weather.home",
    ]:
        assert not is_actionable_capture(entity_id), entity_id


def test_actuator_domains_are_actionable_including_unobserved() -> None:
    # The action-mode widening exists for devices outside the observe list —
    # anything a human can deliberately set must stay demonstrable.
    for entity_id in [
        "light.desk",
        "switch.kettle",
        "media_player.tv",
        "climate.bedroom",
        "cover.blinds",
        "lock.front_door",
        "scene.movie",  # not in OBSERVABLE_DOMAINS at all
        "vacuum.robot",
        "input_boolean.flag",
        "some_custom_thing.device",  # unknown domains stay open, like detection
    ]:
        assert is_actionable_capture(entity_id), entity_id


def test_sensing_states_never_map_to_a_service() -> None:
    # Guards sessions recorded before capture learned to skip sensing domains:
    # no binary_sensor.turn_on service exists, so a direct save must refuse.
    assert state_to_action("binary_sensor.office_motion", "on") is None
    assert state_to_action("device_tracker.phone", "home") is None
    assert state_to_action("event.front_room_remote_action", "toggle") is None


def test_clear_kind_empties_one_bucket_without_touching_the_rest() -> None:
    session = _session()
    assert session.clear_kind("trigger") == 2
    assert session.triggers == []
    assert [i.entity_id for i in session.actions] == [DESK]  # actions survive
    assert session.mode == "action" and session.notes == "weekdays only"
    assert session.clear_kind("trigger") == 0  # idempotent
    assert session.clear_kind("action") == 1


# -- proposals live in the behaviours list as stable candidates --------------


def test_session_persists_the_pending_candidate_id() -> None:
    session = RecordingSession()
    session.proposal_id = "rec-abc123"
    assert session.to_dict()["proposal_id"] == "rec-abc123"
    assert RecordingSession.from_dict(session.to_dict()).proposal_id == "rec-abc123"
    assert RecordingSession.from_dict({}).proposal_id is None  # lenient load

    session.clear()
    assert session.proposal_id is None  # discard forgets the candidate too


# -- meaningful names derived from the automation --------------------------------


def test_suggest_native_name_reads_like_the_routine() -> None:
    name = suggest_native_name(
        {
            "triggers": [
                {
                    "platform": "state",
                    "entity_id": "media_player.front_room_appletv",
                    "to": "paused",
                },
                {
                    "platform": "state",
                    "entity_id": "media_player.front_room_appletv",
                    "to": "playing",
                },
            ],
            "actions": [
                {
                    "choose": [
                        {
                            "conditions": "{{ trigger.to_state.state == 'paused' }}",
                            "sequence": [
                                {
                                    "action": "light.turn_on",
                                    "target": {"entity_id": "light.front_room_big_light"},
                                }
                            ],
                        },
                        {
                            "conditions": "{{ trigger.to_state.state == 'playing' }}",
                            "sequence": [
                                {
                                    "action": "light.turn_off",
                                    "target": {"entity_id": "light.front_room_big_light"},
                                }
                            ],
                        },
                    ]
                }
            ],
            "mode": "queued",
        }
    )
    assert name == "Front room appletv paused → turn on front room big light"


def test_suggest_native_name_variants() -> None:
    # First action found inside a choose branch; entity list targets work.
    assert (
        suggest_native_name(
            {
                "triggers": [{"trigger": "state", "entity_id": "binary_sensor.office_presence"}],
                "actions": [
                    {
                        "choose": [
                            {
                                "sequence": [
                                    {
                                        "action": "switch.turn_off",
                                        "target": {"entity_id": ["light.desk_lamp"]},
                                    },
                                ]
                            }
                        ]
                    }
                ],
            }
        )
        == "Office presence → turn off desk lamp"
    )
    # Trigger with no `to` and an action without a target: still readable.
    assert (
        suggest_native_name(
            {
                "triggers": [{"trigger": "event", "domain": "button"}],
                "actions": [{"action": "notify.mobile", "data": {"message": "hi"}}],
            }
        )
        == ""
    )  # no trigger entity at all → caller keeps its fallback
    assert suggest_native_name({"actions": [{"action": "light.turn_on"}]}) == ""
