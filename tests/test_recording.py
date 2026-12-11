"""Unit tests for the pure recording module: session, prompts, guardrails."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.phil9000 import recording
from custom_components.phil9000.automation_presentation import (
    suggest_native_name,
    summarise_automation,
)
from custom_components.phil9000.proposal import pattern_evidence_from_recording_demo
from custom_components.phil9000.recording import (
    RecordedItem,
    RecordingSession,
    is_actionable_capture,
    state_to_action,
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


# -- native (HA automation) helpers ----------------------------------------------


def test_native_enrichment_prompt_carries_skeleton_whitelist_and_notes() -> None:
    from custom_components.phil9000.prompts import build_native_enrichment_prompt
    from custom_components.phil9000.yaml_store import dump_yaml_string

    skeleton = {
        "triggers": [{"platform": "state", "entity_id": MOTION, "to": "on"}],
        "conditions": [],
        "actions": [{"action": "switch.turn_on", "target": {"entity_id": DESK}}],
        "mode": "single",
    }
    prompt = build_native_enrichment_prompt(_session(), skeleton, allowed_entities={MOTION, DESK})
    # The automation is shown as already written — the model enriches, it
    # does not author (v0.20.0: the reply is the small JSON add-on).
    assert "ALREADY written the automation" in prompt
    assert dump_yaml_string(skeleton) in prompt
    assert f"- {MOTION}" in prompt and f"- {DESK}" in prompt
    assert "does: action:" in prompt  # recorded actions carry their
    # deterministic service calls
    assert '"conditions"' in prompt and '"actions"' in prompt  # the JSON shape
    # notes are demanded as the only reason to add anything
    assert "The user's notes" in prompt


def test_extract_automation_yaml_handles_fence_and_bare() -> None:
    from custom_components.phil9000.prompts import extract_automation_yaml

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
    from custom_components.phil9000.automation_presentation import summarise_automation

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


def test_direct_native_build_single_event_press_bare_trigger() -> None:
    """A recorded event.* press compiles WITHOUT `to:`.

    An event entity's state is the fire timestamp (never "on"), so a `to:`
    match on the press type can never fire — the live 2026-12-01 demo proved
    the direct build emitted exactly that dead trigger.
    """
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        "",
        "on",
        datetime(2026, 12, 1, 16, 43, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture(
        "action",
        "input_boolean.beehive_occupied",
        "off",
        "on",
        datetime(2026, 12, 1, 16, 44, tzinfo=UTC),
    )

    config = direct_native_automation(session)
    assert len(config["triggers"]) == 1
    assert "to" not in config["triggers"][0]
    # Not a pair: actions replay flat, no choose; the recorded press kind
    # survives as a top-level event_type condition (fires, unlike a `to:`).
    assert config["actions"][0]["action"] == "input_boolean.turn_on"
    guard = config["conditions"][0]["value_template"]
    assert "trigger.to_state.attributes.event_type" in guard
    assert '== "on"' in guard
    # The template must CLOSE: a single `}` is a TemplateSyntaxError HA
    # refuses at Create (the paired-event build was silently one brace short).
    assert guard.endswith('" }}')


def test_direct_native_build_pairs_an_event_button_demo() -> None:
    """on-press → occupied on, off-press → occupied off: ONE trigger, two branches.

    Duplicate bare triggers on one event entity would BOTH fire on every
    press (each press moves the timestamp state), running every branch —
    so both presses share one trigger and the choose branches on the
    `event_type` state attribute instead of trigger.id or `to:`.
    """
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        "",
        "on",
        datetime(2026, 12, 1, 16, 46, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture(
        "action",
        "input_boolean.beehive_occupied",
        "off",
        "on",
        datetime(2026, 12, 1, 16, 46, 1, tzinfo=UTC),
    )
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        "on",
        "off",
        datetime(2026, 12, 1, 16, 46, 2, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture(
        "action",
        "input_boolean.beehive_occupied",
        "on",
        "off",
        datetime(2026, 12, 1, 16, 46, 3, tzinfo=UTC),
    )

    config = direct_native_automation(session)
    assert len(config["triggers"]) == 1, "both presses must share one trigger"
    assert "to" not in config["triggers"][0]
    choose = config["actions"][0]["choose"]
    assert len(choose) == 2
    for branch, press in zip(choose, ("on", "off"), strict=True):
        condition = branch["conditions"][0]
        assert condition["condition"] == "template"
        assert "trigger.to_state.attributes.event_type" in condition["value_template"]
        # jinja_str emits the double-quoted literal form.
        assert f'== "{press}"' in condition["value_template"]
    assert choose[0]["sequence"][0]["action"] == "input_boolean.turn_on"
    assert choose[1]["sequence"][0]["action"] == "input_boolean.turn_off"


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


def test_timestamp_to_state_looks_like_a_timestamp() -> None:
    from custom_components.phil9000.recording import _looks_like_timestamp

    assert _looks_like_timestamp(PRESS_AT)
    assert not _looks_like_timestamp("on")
    assert not _looks_like_timestamp("22.5")
    assert not _looks_like_timestamp("")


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


# -- legacy device-trigger presses: the config is the contract ----------------


BEEHIVE_ID = "e2a5c33f07fb6ac88ad5ac18dae67520"


def _device_trigger(subtype: str) -> dict[str, str]:
    return {
        "platform": "device",
        "domain": "mqtt",
        "device_id": BEEHIVE_ID,
        "type": "action",
        "subtype": subtype,
    }


def test_press_with_trigger_config_compiles_verbatim_device_trigger() -> None:
    """A legacy press builds the block the UI writes — not a state trigger.

    The synthesized ``event.*`` id has no entity anywhere in HA, so a state
    trigger aimed at it can never fire (the dead-automation bug of
    2026-12-01). With the captured device-trigger config the compile copies
    it verbatim plus an id; the subtype filter lives INSIDE the trigger, so
    a single-press demo needs no conditions at all.
    """
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "on",
        datetime(2026, 12, 1, 17, 34, tzinfo=UTC),
        trigger_config=_device_trigger("on"),
    )
    session.set_mode("action")
    session.capture(
        "action",
        "switch.desk",
        "off",
        "on",
        datetime(2026, 12, 1, 17, 34, 5, tzinfo=UTC),
    )

    config = direct_native_automation(session)
    assert config["triggers"] == [{**_device_trigger("on"), "id": "d1"}]
    assert config["actions"][0]["action"] == "switch.turn_on"
    assert "conditions" not in config, "the subtype inside the trigger IS the kind"


def test_device_trigger_pair_branches_on_trigger_id() -> None:
    """on → desk on, off → desk off: two device triggers, choose on trigger.id."""
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "on",
        datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
        trigger_config=_device_trigger("on"),
    )
    session.set_mode("action")
    session.capture(
        "action", "switch.desk", "off", "on", datetime(2026, 12, 1, 18, 0, 1, tzinfo=UTC)
    )
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "off",
        datetime(2026, 12, 1, 18, 1, tzinfo=UTC),
        trigger_config=_device_trigger("off"),
    )
    session.set_mode("action")
    session.capture(
        "action", "switch.desk", "on", "off", datetime(2026, 12, 1, 18, 1, 1, tzinfo=UTC)
    )

    config = direct_native_automation(session)
    assert config["triggers"] == [
        {**_device_trigger("on"), "id": "d1"},
        {**_device_trigger("off"), "id": "d2"},
    ]
    choose = config["actions"][0]["choose"]
    assert [branch["conditions"][0]["value_template"] for branch in choose] == [
        "{{ trigger.id == 'd1' }}",
        "{{ trigger.id == 'd2' }}",
    ]
    assert choose[0]["sequence"][0]["action"] == "switch.turn_on"
    assert choose[1]["sequence"][0]["action"] == "switch.turn_off"


def test_direct_native_build_refuses_an_unpairable_toggle_pair() -> None:
    """Both presses, then both target states: refuse, never flat-replay.

    The 2026-12-03 beehive demo: capture recorded on + off as triggers and
    only then the boolean's on + off as actions. Both actions bucket under
    the last press, so a flat build would run turn_on AND turn_off after
    either press — the boolean always ends off, whichever button is pressed.
    """
    from custom_components.phil9000.recording import direct_native_automation

    occupied = "input_boolean.beehive_occupied"
    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "on",
        datetime(2026, 12, 3, 17, 30, tzinfo=UTC),
        trigger_config=_device_trigger("on"),
    )
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "off",
        datetime(2026, 12, 3, 17, 31, tzinfo=UTC),
        trigger_config=_device_trigger("off"),
    )
    session.set_mode("action")
    session.capture("action", occupied, "off", "on", datetime(2026, 12, 3, 17, 32, tzinfo=UTC))
    session.capture("action", occupied, "on", "off", datetime(2026, 12, 3, 17, 33, tzinfo=UTC))

    with pytest.raises(ValueError, match="toggle pair"):
        direct_native_automation(session)


def test_direct_native_build_allows_flat_actions_that_do_not_conflict() -> None:
    """Two triggers, actions after both — still flat when nothing undoes
    anything: "either arrival → desk and lamp on" is a legitimate OR demo."""
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture("trigger", MOTION, "off", "on", datetime(2026, 12, 3, 8, 0, tzinfo=UTC))
    session.capture(
        "trigger", "sensor.workbench_power", "low", "high", datetime(2026, 12, 3, 8, 1, tzinfo=UTC)
    )
    session.set_mode("action")
    session.capture("action", DESK, "off", "on", datetime(2026, 12, 3, 8, 2, tzinfo=UTC))
    session.capture("action", LAMP, "off", "on", datetime(2026, 12, 3, 8, 3, tzinfo=UTC))

    config = direct_native_automation(session)
    assert [action["action"] for action in config["actions"]] == [
        "switch.turn_on",
        "light.turn_on",
    ]
    assert "choose" not in config["actions"][0]


def test_repeat_presses_of_one_kind_share_one_device_trigger() -> None:
    """Duplicate identical triggers would each fire on every press — the
    demo may press the same button twice, the config compiles to one trigger."""
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "on",
        datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
        trigger_config=_device_trigger("on"),
    )
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "on",
        datetime(2026, 12, 1, 18, 2, tzinfo=UTC),
        trigger_config=_device_trigger("on"),
    )
    session.set_mode("action")
    session.capture(
        "action", "switch.desk", "off", "on", datetime(2026, 12, 1, 18, 2, 1, tzinfo=UTC)
    )

    config = direct_native_automation(session)
    assert config["triggers"] == [{**_device_trigger("on"), "id": "d1"}]


def test_press_without_config_is_backfilled_from_the_live_map() -> None:
    """A demo recorded before configs were kept still builds — while the
    button is observed, the watch's live (id, kind) -> config map revives it."""
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "on",
        datetime(2026, 12, 1, 17, 34, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture(
        "action", "switch.desk", "off", "on", datetime(2026, 12, 1, 17, 34, 5, tzinfo=UTC)
    )

    config = direct_native_automation(
        session, press_triggers={("event.beehive_button_action", "on"): _device_trigger("on")}
    )
    assert config["triggers"] == [{**_device_trigger("on"), "id": "d1"}]


def test_synthesized_press_without_any_config_refuses_to_build() -> None:
    """The honest failure: a press whose id is PHIL9000-synthesized but has
    no config (row or live map) CANNOT fire as an automation — refuse the
    Create with the re-record remedy instead of writing a dead trigger."""
    from custom_components.phil9000.recording import direct_native_automation

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "long_press",  # a kind the live watch no longer reports
        datetime(2026, 12, 1, 17, 34, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture(
        "action", "switch.desk", "off", "on", datetime(2026, 12, 1, 17, 34, 5, tzinfo=UTC)
    )

    with pytest.raises(ValueError, match="predates device-trigger capture"):
        direct_native_automation(
            session, press_triggers={("event.beehive_button_action", "on"): _device_trigger("on")}
        )


def test_recorded_item_roundtrips_trigger_config() -> None:
    """recording.yaml must carry the config through a save/load — a crash
    mid-demonstration may not lose the only buildable trigger shape."""
    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        None,
        "on",
        datetime(2026, 12, 1, 17, 34, tzinfo=UTC),
        trigger_config=_device_trigger("on"),
    )

    item = session.triggers[0]
    loaded = RecordedItem.from_dict(item.to_dict())
    assert loaded.trigger_config == _device_trigger("on")

    # Boundary: a pre-v0.20 row (no key) loads as None, not KeyError.
    legacy = item.to_dict()
    del legacy["trigger_config"]
    assert RecordedItem.from_dict(legacy).trigger_config is None
    # A hand-edited non-dict is None, never a poison into the compiler.
    broken = item.to_dict()
    broken["trigger_config"] = "device"
    assert RecordedItem.from_dict(broken).trigger_config is None


# -- ambiguous toggle demos step down to a model-resolved pairing -------------


def _two_phase_toggle_session() -> RecordingSession:
    """The live shape: press on, press off, then both target states later.

    Both actions fall after both presses, so the flat build would run
    ``turn_on`` then ``turn_off`` after either press. This is the
    demonstration the step-down exists for.
    """
    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        "",
        "on",
        datetime(2026, 12, 9, 17, 23, 21, tzinfo=UTC),
        trigger_config=_device_trigger("on"),
    )
    session.capture(
        "trigger",
        "event.beehive_button_action",
        "on",
        "off",
        datetime(2026, 12, 9, 17, 23, 22, tzinfo=UTC),
        trigger_config=_device_trigger("off"),
    )
    session.set_mode("action")
    session.capture(
        "action",
        "input_boolean.beehive_occupied",
        "off",
        "on",
        datetime(2026, 12, 9, 17, 23, 56, tzinfo=UTC),
    )
    session.capture(
        "action",
        "input_boolean.beehive_occupied",
        "on",
        "off",
        datetime(2026, 12, 9, 17, 23, 58, tzinfo=UTC),
    )
    return session


def test_ambiguous_toggle_demo_raises_the_stepdown_error() -> None:
    """The refusal is a typed outcome carrying the compile's own parts."""
    from custom_components.phil9000.recording import (
        AmbiguousDemonstrationError,
        direct_native_automation,
    )

    with pytest.raises(AmbiguousDemonstrationError) as caught:
        direct_native_automation(_two_phase_toggle_session())
    ambiguity = caught.value
    # Still a ValueError: every caller that has not learned the fallback
    # keeps treating it as the refusal it was.
    assert isinstance(ambiguity, ValueError)
    assert "both halves of a toggle pair" in str(ambiguity)
    # The compiled trigger block, verbatim, ids included.
    assert [trigger["id"] for trigger in ambiguity.triggers] == ["d1", "d2"]
    assert ambiguity.positions == ["d1", "d2"]
    assert len(ambiguity.branch_conditions) == 2
    # Every replayable action, in recorded order, is what the model indexes.
    assert [action["action"] for action in ambiguity.actions] == [
        "input_boolean.turn_on",
        "input_boolean.turn_off",
    ]


def test_assemble_paired_automation_builds_the_choose() -> None:
    """The model's grouping becomes a choose — triggers still the compile's."""
    from custom_components.phil9000.recording import (
        AmbiguousDemonstrationError,
        assemble_paired_automation,
        direct_native_automation,
    )

    session = _two_phase_toggle_session()
    with pytest.raises(AmbiguousDemonstrationError) as caught:
        direct_native_automation(session)
    ambiguity = caught.value

    config = assemble_paired_automation(ambiguity, {"p1": [0], "p2": [1]})
    assert config["mode"] == "single"
    assert config["triggers"] == ambiguity.triggers
    branches = config["actions"][0]["choose"]
    assert len(branches) == 2
    assert branches[0]["conditions"] == ambiguity.branch_conditions[0]
    assert branches[0]["sequence"] == [ambiguity.actions[0]]
    assert branches[1]["sequence"] == [ambiguity.actions[1]]


def test_assemble_paired_automation_refuses_anything_but_a_permutation() -> None:
    """One refusal per containment rule; nothing half-assembled escapes."""
    from custom_components.phil9000.recording import (
        AmbiguousDemonstrationError,
        assemble_paired_automation,
        direct_native_automation,
    )

    with pytest.raises(AmbiguousDemonstrationError) as caught:
        direct_native_automation(_two_phase_toggle_session())
    ambiguity = caught.value

    refusals = [
        ({"p1": [0], "p2": [0]}, "exactly one press"),  # duplicated
        ({"p1": [0]}, "exactly the recorded presses"),  # dropped press
        ({"p1": [0], "p2": [1], "p3": []}, "exactly the recorded presses"),
        ({"p1": [0], "p2": []}, "at least one recorded action"),
        ({"p1": [0], "p2": [2]}, "only 0..1 were recorded"),
        ({"p1": [0], "p2": ["1"]}, "action indices must be integers"),
        ({"p1": [0], "p2": [True]}, "action indices must be integers"),
        (["0", "1"], "not a JSON object"),
        ({}, "exactly the recorded presses"),
    ]
    for pairing, message in refusals:
        with pytest.raises(ValueError, match=message):
            assemble_paired_automation(ambiguity, pairing)


def test_assemble_paired_automation_covers_an_event_entity_demo() -> None:
    """Event presses share ONE trigger; the branch conditions still differ."""
    from custom_components.phil9000.recording import (
        AmbiguousDemonstrationError,
        assemble_paired_automation,
        direct_native_automation,
    )

    session = RecordingSession()
    session.set_mode("trigger")
    session.capture(
        "trigger",
        "event.beehive_button_action",
        "",
        "on",
        datetime(2026, 12, 9, 17, 23, 21, tzinfo=UTC),
    )
    session.capture(
        "trigger",
        "event.beehive_button_action",
        "on",
        "off",
        datetime(2026, 12, 9, 17, 23, 22, tzinfo=UTC),
    )
    session.set_mode("action")
    session.capture(
        "action",
        "input_boolean.beehive_occupied",
        "off",
        "on",
        datetime(2026, 12, 9, 17, 23, 56, tzinfo=UTC),
    )
    session.capture(
        "action",
        "input_boolean.beehive_occupied",
        "on",
        "off",
        datetime(2026, 12, 9, 17, 23, 58, tzinfo=UTC),
    )

    with pytest.raises(AmbiguousDemonstrationError) as caught:
        direct_native_automation(session)
    ambiguity = caught.value
    assert len(ambiguity.triggers) == 1  # one shared event trigger
    assert len(ambiguity.branch_conditions) == 2
    assert ambiguity.branch_conditions[0] != ambiguity.branch_conditions[1]

    config = assemble_paired_automation(ambiguity, {"p1": [0], "p2": [1]})
    assert len(config["triggers"]) == 1
    branches = config["actions"][0]["choose"]
    assert '== "on"' in branches[0]["conditions"][0]["value_template"]
    assert '== "off"' in branches[1]["conditions"][0]["value_template"]
    assert branches[0]["sequence"][0]["action"] == "input_boolean.turn_on"


def test_assemble_paired_automation_keeps_each_branch_in_recorded_order() -> None:
    """Two presses, three actions: one branch owns two, in recorded order."""
    from custom_components.phil9000.recording import (
        AmbiguousDemonstrationError,
        assemble_paired_automation,
        direct_native_automation,
    )

    session = RecordingSession()
    session.set_mode("trigger")
    at = datetime(2026, 12, 9, 17, 23, 0, tzinfo=UTC)
    session.capture("trigger", "media_player.tv", "playing", "paused", at)
    session.capture("trigger", "media_player.tv", "paused", "playing", at + timedelta(seconds=1))
    session.set_mode("action")
    session.capture("action", "light.big", "off", "on", at + timedelta(seconds=10))
    session.capture("action", "light.big", "on", "off", at + timedelta(seconds=11))
    session.capture("action", "switch.desk", "off", "on", at + timedelta(seconds=12))

    with pytest.raises(AmbiguousDemonstrationError) as caught:
        direct_native_automation(session)
    ambiguity = caught.value
    assert len(ambiguity.actions) == 3

    config = assemble_paired_automation(ambiguity, {"p1": [0, 2], "p2": [1]})
    branches = config["actions"][0]["choose"]
    assert [entry["action"] for entry in branches[0]["sequence"]] == [
        "light.turn_on",
        "switch.turn_on",
    ]
    assert [entry["action"] for entry in branches[1]["sequence"]] == ["light.turn_off"]

    # Three presses over three distinct triggers partition exactly once each.
    session.capture(
        "trigger", "binary_sensor.office_motion", "off", "on", at + timedelta(seconds=2)
    )
    with pytest.raises(AmbiguousDemonstrationError) as caught:
        direct_native_automation(session)
    ambiguity = caught.value
    assert len(ambiguity.actions) == 3
    config = assemble_paired_automation(ambiguity, {"p1": [0], "p2": [1], "p3": [2]})
    assert [len(branch["sequence"]) for branch in config["actions"][0]["choose"]] == [1, 1, 1]
