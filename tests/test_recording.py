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
from custom_components.phil9000.recording import (
    RecordingSession,
    apply_refined_definition,
    build_behaviour_refine_prompt,
    build_recording_prompt,
    direct_behaviour,
    is_actionable_capture,
    parse_automation_reply,
    proposal_to_behaviour,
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


def test_conversation_capped() -> None:
    monkeypatch_marker = RecordingSession()
    for index in range(15):
        monkeypatch_marker.add_turn("user" if index % 2 == 0 else "assistant", f"t{index}")
    assert len(monkeypatch_marker.conversation) == recording.MAX_CONVERSATION_TURNS
    assert monkeypatch_marker.conversation[-1]["text"] == "t14"
    assert monkeypatch_marker.conversation[0]["role"] == "assistant"


def test_round_trip_preserves_the_session() -> None:
    session = _session()
    session.proposal = {"name": "Work starts", "steps": [], "actions": []}
    session.add_turn("assistant", "Made you a thing.")
    restored = RecordingSession.from_dict(json.loads(json.dumps(session.to_dict())))
    assert restored.mode == session.mode
    assert [(i.entity_id, i.from_state, i.to_state) for i in restored.triggers] == [
        (i.entity_id, i.from_state, i.to_state) for i in session.triggers
    ]
    assert [i.item_id for i in restored.triggers] == [i.item_id for i in session.triggers]
    assert restored.notes == "weekdays only"
    assert restored.proposal == session.proposal
    assert restored.conversation == session.conversation
    assert restored.started_at == session.started_at


def test_from_dict_is_lenient() -> None:
    restored = RecordingSession.from_dict(
        {
            "mode": "bogus",  # unknown mode -> disarmed, not a crash
            "triggers": [{"entity_id": MOTION}, {"nope": 1}],  # rows without `at` skipped
            "actions": "not a list",
            "notes": 42,
            "proposal": ["nope"],  # only dicts are proposals
            "conversation": [{"role": "wizard", "text": "?"}],
            "started_at": "nonsense",
        }
    )
    assert restored.mode is None
    assert restored.triggers == []
    assert restored.actions == []
    assert restored.notes == "42"
    assert restored.proposal is None
    assert restored.conversation == []
    assert restored.started_at is None


def test_clear_discards_everything() -> None:
    session = _session()
    session.clear()
    assert session.is_empty()


# -- prompts ----------------------------------------------------------------


def test_first_prompt_shows_the_demonstration() -> None:
    session = _session()
    prompt = build_recording_prompt(session, known=[])
    assert MOTION in prompt
    assert f"{DESK} off -> on" in prompt
    assert "weekdays only" in prompt
    assert "sensor.workbench_power" in prompt
    # the gap between the two triggers is the model's cue for max_gap_seconds
    assert "(+90s)" in prompt


def test_refine_prompt_carries_proposal_conversation_and_request() -> None:
    session = _session()
    session.proposal = {"name": "Work starts", "steps": [{"entity_id": MOTION, "to_state": "on"}]}
    session.add_turn("assistant", "I wired motion to the desk.")
    prompt = build_recording_prompt(session, message="make it weekdays only", known=[])
    assert "Work starts" in prompt
    assert "make it weekdays only" in prompt
    assert "I wired motion to the desk." in prompt
    assert MOTION in prompt


def test_recording_prompts_open_with_the_json_output_rule() -> None:
    """HA's ai_task service wraps prompts in a "Home Assistant expert" system
    message under which small models answer as a chatty analyst — a Qwen3-8B
    agent wrote 1k+ tokens of "Let me analyze…" prose without any JSON. The
    override in the user message (verified 3/3 against the live agent) makes
    the same model reply with clean JSON."""
    session = _session()
    assert build_recording_prompt(session, known=[]).startswith(LLM_JSON_OUTPUT_RULE)
    session.proposal = {"name": "Work starts"}
    refine = build_recording_prompt(session, message="make it weekdays only", known=[])
    assert refine.startswith(LLM_JSON_OUTPUT_RULE)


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


def test_apply_refined_definition_keeps_identity_and_users_rename() -> None:
    target = _created_recording()
    target.custom_name = True  # the user renamed it in the panel
    revised = proposal_to_behaviour(
        {
            "name": "Model Chosen Name",
            "description": "Only on the weekend, and the lamp dims too.",
            "steps": [
                {"entity_id": "media_player.tv", "to_state": "paused", "max_gap_seconds": 90}
            ],
            "actions": [
                {"domain": "light", "service": "turn_off", "entity_id": "light.big", "data": {}}
            ],
            "weekdays": [],
            "time_start": None,
            "cooldown_seconds": 120,
        },
        behaviour_id=target.id,
    )
    apply_refined_definition(target, revised)
    assert target.id == "rec-abc123"  # identity intact
    assert target.status is BehaviourStatus.CONFIRMED
    assert target.name == "Front Room TV Pause Light"  # the user's rename wins
    assert target.description == "Only on the weekend, and the lamp dims too."
    assert target.steps[0].max_gap_seconds == 90
    assert target.actions[0].service == "turn_off"
    assert target.cooldown_seconds == 120
    # Without a user rename, the model's name applies.
    other = _created_recording()
    apply_refined_definition(other, revised)
    assert other.name == "Model Chosen Name"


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


def test_known_behaviours_are_listed() -> None:
    from custom_components.phil9000.seed import end_of_work_day

    known = [end_of_work_day()]
    prompt = build_recording_prompt(_session(), known=known)
    assert "End of work day" in prompt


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


def test_proposal_to_behaviour_is_confirmed_and_complete() -> None:
    result = parse_automation_reply(
        _reply(weekdays=[1, 2, 3, 4, 5], time_start="17:00", time_end="19:00"), _session()
    )
    assert result is not None and result.proposal is not None
    behaviour = proposal_to_behaviour(result.proposal)
    assert behaviour.id.startswith("rec-")
    assert behaviour.status is BehaviourStatus.CONFIRMED
    assert behaviour.confidence == 1.0
    assert behaviour.weekdays == {1, 2, 3, 4, 5}
    assert behaviour.time_start == datetime.strptime("17:00", "%H:%M").time()
    assert behaviour.actions[0].entity_id == DESK
    assert behaviour.cooldown_seconds == 3600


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


def test_direct_behaviour_replays_the_demonstration() -> None:
    session = _session()
    behaviour = direct_behaviour(session)
    assert behaviour.status is BehaviourStatus.CONFIRMED
    assert behaviour.name == "Recorded routine"
    assert [s.entity_id for s in behaviour.steps] == [MOTION, "sensor.workbench_power"]
    # observed gap 90s -> 180s with slack, within the sane band
    assert behaviour.steps[1].max_gap_seconds == 180
    assert behaviour.actions[0].domain == "switch"
    assert behaviour.actions[0].service == "turn_on"
    assert "weekdays only" in behaviour.description


def test_direct_behaviour_points_at_the_llm_when_needed() -> None:
    session = _session()
    session.actions = []
    session.capture(
        "action",
        "input_select.mode",
        "idle",
        "movie",
        datetime(2026, 11, 25, 18, 2, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="LLM agent"):
        direct_behaviour(session)

    empty = RecordingSession()
    with pytest.raises(ValueError, match="trigger"):
        direct_behaviour(empty)
    triggers_only = RecordingSession()
    triggers_only.capture("trigger", MOTION, "off", "on", datetime(2026, 11, 25, tzinfo=UTC))
    with pytest.raises(ValueError, match="action"):
        direct_behaviour(triggers_only)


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


def test_direct_behaviour_wildcards_press_triggers() -> None:
    behaviour = direct_behaviour(_press_session())
    assert behaviour.steps[0].entity_id == PRESS
    assert behaviour.steps[0].to_state == "*"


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


def test_event_captures_read_as_presses_in_the_prompt() -> None:
    prompt = build_recording_prompt(_press_event_session(), known=[])
    assert "event.bedside_button fired toggle" in prompt
    assert "None -> toggle" not in prompt


def test_press_steps_stay_exact_not_wildcards() -> None:
    # Event types repeat by design: "toggle" is the right to_state forever.
    behaviour = direct_behaviour(_press_event_session())
    assert behaviour.steps[0].entity_id == "event.bedside_button"
    assert behaviour.steps[0].to_state == "toggle"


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


def test_proposal_to_behaviour_keeps_a_given_id() -> None:
    """Refines and list-confirmations must rewrite the same candidate."""
    proposal: dict = {
        "name": "Evening handoff",
        "steps": [{"entity_id": DESK, "to_state": "on"}],
        "actions": [],
    }
    assert proposal_to_behaviour(proposal, behaviour_id="rec-fixed").id == "rec-fixed"
    fresh = proposal_to_behaviour(proposal)
    assert fresh.id.startswith("rec-") and fresh.id != "rec-fixed"
    assert fresh.status.value == "confirmed"  # save path stays confirmed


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
