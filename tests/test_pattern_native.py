"""Pure tests for pattern_native: the learned-pattern → native automation compiler.

These lock the translation contract (docs/native-automations-migration.md,
Phase 3 amendment): deterministic, HA-free, and honest about the fidelity
approximations documented in pattern_native's module docstring.
"""

from __future__ import annotations

from datetime import time

import pytest

from custom_components.phil9000.models import Behaviour, BehaviourAction, BehaviourStep
from custom_components.phil9000.pattern_native import compile_behaviour

OFFICE = "binary_sensor.office_presence"
KITCHEN = "binary_sensor.kitchen_presence"


def _behaviour(*steps: BehaviourStep, **kwargs) -> Behaviour:
    kwargs.setdefault("id", "llm-deadbeef")
    kwargs.setdefault("name", "End of work day")
    kwargs.setdefault("description", "Office off then kitchen on.")
    return Behaviour(steps=list(steps), **kwargs)


def test_two_step_sequence_triggers_on_the_last_step():
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep(KITCHEN, "on", max_gap_seconds=180),
    )
    compiled = compile_behaviour(behaviour)

    assert compiled.config["triggers"] == [{"platform": "state", "entity_id": KITCHEN, "to": "on"}]
    (condition,) = compiled.config["conditions"]
    assert condition["condition"] == "template"
    template = condition["value_template"]
    assert template.startswith("{{") and template.endswith("}}")
    # state still held, correct order, and the gap belongs to the ARRIVED
    # step (the trigger here): 180 s.
    assert f"states['{OFFICE}'].state == \"off\"" in template
    assert f"states['{KITCHEN}'].last_changed - states['{OFFICE}'].last_changed" in template
    assert "timedelta(seconds=180)" in template
    assert compiled.config["mode"] == "single"
    assert compiled.config["max_exceeded"] == "silent"
    # identity belongs to the caller: no id/alias/description in the config.
    assert not {"id", "alias", "description"} & set(compiled.config)


def test_three_step_chain_anchors_each_step_on_its_successor():
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off", max_gap_seconds=60),
        BehaviourStep(KITCHEN, "on", max_gap_seconds=180),
        BehaviourStep("light.kitchen", "on", max_gap_seconds=90),
    )
    first, second = compile_behaviour(behaviour).config["conditions"]

    # step 0 is checked against step 1's change, within step 1's gap.
    assert (
        f"states['{KITCHEN}'].last_changed - states['{OFFICE}'].last_changed"
        in (first["value_template"])
    )
    assert "timedelta(seconds=180)" in first["value_template"]
    # step 1 is checked against the trigger step, within its gap.
    assert (
        f"states['light.kitchen'].last_changed - states['{KITCHEN}'].last_changed"
        in (second["value_template"])
    )
    assert "timedelta(seconds=90)" in second["value_template"]


def test_single_step_needs_no_conditions():
    behaviour = _behaviour(BehaviourStep(KITCHEN, "on"))
    compiled = compile_behaviour(behaviour)
    assert compiled.config["triggers"][0]["to"] == "on"
    assert compiled.config["conditions"] == []


def test_any_change_step_has_no_to_and_no_equality():
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep("input_button.wakeup", "*"),
    )
    compiled = compile_behaviour(behaviour)
    assert "to" not in compiled.config["triggers"][0]
    (condition,) = compiled.config["conditions"]
    assert f"states['{OFFICE}'].state == \"off\"" in condition["value_template"]
    # the any-change step contributes no equality check of its own
    assert "'*'" not in condition["value_template"]


def test_event_press_last_step_matches_the_attribute_not_the_state():
    # Event entities carry the press type in an attribute; their state is a
    # timestamp, so a `to:` on the type string would never fire.
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep("event.bedside_button", "toggle", max_gap_seconds=60),
    )
    compiled = compile_behaviour(behaviour)
    trigger = compiled.config["triggers"][0]
    assert trigger["entity_id"] == "event.bedside_button" and "to" not in trigger
    press, prev = compiled.config["conditions"]
    assert press["value_template"] == (
        '{{ trigger.to_state is not none and trigger.to_state.attributes.event_type == "toggle" }}'
    )
    assert f"state_attr('{OFFICE}'" not in prev["value_template"]  # plain sensor step


def test_state_values_carrying_quotes_compile_to_one_literal():
    """Review #5 F7: a to_state holding an apostrophe closed the old
    single-quoted Jinja literal — the compiled template broke or silently
    changed meaning. State values compile as JSON string literals, so
    "Bob's Phone" stays exactly one string."""
    behaviour = _behaviour(
        BehaviourStep("media_player.living_room", "Bob's Phone"),
        BehaviourStep(KITCHEN, "on"),
    )
    (condition,) = compile_behaviour(behaviour).config["conditions"]
    assert (
        "states['media_player.living_room'].state == \"Bob's Phone\""
        in (condition["value_template"])
    )
    assert (
        condition["value_template"].count("Bob") == 1
    )  # the value appears once, inside its literal


def test_event_trigger_condition_survives_a_removed_entity():
    """Review #5 F7: HA fires a state trigger with to_state None when the
    tracked entity is removed; the unguarded attribute read errored every
    such firing. The compiled condition short-circuits on None."""
    behaviour = _behaviour(
        BehaviourStep("event.bedside_button", "toggle", max_gap_seconds=60),
    )
    compiled = compile_behaviour(behaviour)
    (press,) = compiled.config["conditions"]
    assert press["value_template"].startswith("{{ trigger.to_state is not none and ")


def test_event_previous_step_checks_event_type_attribute():
    behaviour = _behaviour(
        BehaviourStep("event.bedside_button", "double"),
        BehaviourStep("light.bedside", "on", max_gap_seconds=30),
    )
    (condition,) = compile_behaviour(behaviour).config["conditions"]
    assert (
        "state_attr('event.bedside_button', 'event_type') == \"double\""
        in (condition["value_template"])
    )


def test_weekdays_and_window_compile_to_one_time_condition():
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep(KITCHEN, "on"),
        weekdays={1, 2, 3, 4, 5},
        time_start=time(16, 0),
        time_end=time(19, 0),
    )
    conditions = compile_behaviour(behaviour).config["conditions"]
    time_conditions = [c for c in conditions if c["condition"] == "time"]
    (time_condition,) = time_conditions
    assert time_condition["weekday"] == ["mon", "tue", "wed", "thu", "fri"]
    assert time_condition["after"] == "16:00"
    assert time_condition["before"] == "19:00"


def test_midnight_wrap_window_is_passed_through():
    # HA's time condition treats after > before as the wrap — the engine's
    # semantics translated 1:1.
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep(KITCHEN, "on"),
        time_start=time(23, 0),
        time_end=time(6, 0),
    )
    conditions = compile_behaviour(behaviour).config["conditions"]
    (time_condition,) = [c for c in conditions if c["condition"] == "time"]
    assert (time_condition["after"], time_condition["before"]) == ("23:00", "06:00")


def test_one_sided_window_compiles_one_sided():
    """F7 regression: an after-only (or before-only) bound compiles a
    one-sided time condition — not no condition, which would fire 24/7."""
    after_only = _behaviour(BehaviourStep(OFFICE, "off"), time_start=time(17, 0))
    (cond,) = [
        c for c in compile_behaviour(after_only).config["conditions"] if c["condition"] == "time"
    ]
    assert cond["after"] == "17:00"
    assert "before" not in cond

    before_only = _behaviour(BehaviourStep(OFFICE, "off"), time_end=time(9, 0))
    (cond2,) = [
        c for c in compile_behaviour(before_only).config["conditions"] if c["condition"] == "time"
    ]
    assert cond2["before"] == "09:00"
    assert "after" not in cond2


def test_out_of_range_weekday_is_dropped_at_compile():
    """F7 regression: a stray weekday 0 (would compile to Sunday via [-1]) or 8
    (IndexError) is dropped; valid days survive."""
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        weekdays={1, 0, 8},
    )
    (cond,) = [
        c for c in compile_behaviour(behaviour).config["conditions"] if c["condition"] == "time"
    ]
    assert cond["weekday"] == ["mon"]


def test_actions_compile_to_service_calls():
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep(KITCHEN, "on"),
    )
    behaviour.actions = [
        BehaviourAction("switch", "turn_off", "switch.desk", {}),
        BehaviourAction("notify", "send_message", "", {"message": "welcome home"}),
    ]
    actions = compile_behaviour(behaviour).config["actions"]
    assert actions[0] == {
        "action": "switch.turn_off",
        "target": {"entity_id": "switch.desk"},
    }
    assert actions[1] == {
        "action": "notify.send_message",
        "data": {"message": "welcome home"},
    }


def test_no_actions_creates_a_replacing_announcement():
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep(KITCHEN, "on"),
    )
    compiled = compile_behaviour(behaviour)
    (action,) = compiled.config["actions"]
    assert action["action"] == "persistent_notification.create"
    assert action["data"]["notification_id"] == "phil9000-detected-llm-deadbeef"
    assert action["data"]["title"] == "PHIL9000: End of work day"
    assert any("Refine" in note for note in compiled.notes)


def test_two_states_of_one_entity_are_refused():
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "on"),
        BehaviourStep(OFFICE, "off", max_gap_seconds=60),
    )
    with pytest.raises(ValueError, match="two states"):
        compile_behaviour(behaviour)


def test_empty_pattern_is_refused():
    with pytest.raises(ValueError, match="no steps"):
        compile_behaviour(_behaviour())


def test_wildcard_and_typed_expectations_of_one_entity_do_not_conflict():
    behaviour = _behaviour(
        BehaviourStep("event.remote", "toggle"),
        BehaviourStep("event.remote", "*", max_gap_seconds=30),
    )
    compiled = compile_behaviour(behaviour)
    # No exception; the typed earlier step is still checked by attribute.
    (condition,) = [c for c in compiled.config["conditions"] if c["condition"] == "template"]
    assert "state_attr('event.remote', 'event_type') == \"toggle\"" in (condition["value_template"])


# -- legacy button presses: the device-trigger map is the only door ------------

PRESSED = "event.bedside_button_action"  # the synthesized bookkeeping id
PRESS_CONFIG = {
    "platform": "device",
    "domain": "mqtt",
    "device_id": "cafe01",
    "type": "button_short_press",
    "subtype": "button_1",
}
PRESS_MAP = {(PRESSED, "click"): PRESS_CONFIG}


def test_press_last_step_compiles_the_map_config_verbatim():
    """The synthesized id has no entity — the map's device trigger copied
    IS the firing shape (v0.20.0). No `to:`, no event_type condition: the
    subtype inside the trigger already is the kind."""
    behaviour = _behaviour(
        BehaviourStep(OFFICE, "off"),
        BehaviourStep(PRESSED, "click", max_gap_seconds=30),
    )
    compiled = compile_behaviour(behaviour, press_triggers=PRESS_MAP)
    assert compiled.config["triggers"] == [dict(PRESS_CONFIG)]
    (condition,) = compiled.config["conditions"]
    # only the ordering condition remains — no event_type template.
    assert "event_type" not in condition["value_template"]
    assert f"states['{OFFICE}'].state == \"off\"" in condition["value_template"]


def test_press_with_no_config_for_its_kind_refuses_to_compile():
    """A press whose id the map knows but whose kind was never observed is
    indistinguishable from the dead `platform: state` shape — refused."""
    behaviour = _behaviour(BehaviourStep(PRESSED, "double"))
    with pytest.raises(ValueError, match="no device trigger"):
        compile_behaviour(behaviour, press_triggers=PRESS_MAP)


def test_press_as_an_earlier_step_is_refused():
    """No native condition asks "was the button pressed in the last five
    minutes" — teach that via Record, says the message."""
    behaviour = _behaviour(
        BehaviourStep(PRESSED, "click"),
        BehaviourStep(KITCHEN, "on", max_gap_seconds=120),
    )
    with pytest.raises(ValueError, match="cannot see a past button press"):
        compile_behaviour(behaviour, press_triggers=PRESS_MAP)


def test_real_event_entity_steps_ignore_the_press_map():
    """A genuine event.* entity is not in the map — its canonical state-row
    handling is unchanged, and an earlier step of one is not refused."""
    behaviour = _behaviour(
        BehaviourStep("event.remote", "toggle"),
        BehaviourStep(KITCHEN, "on", max_gap_seconds=120),
    )
    compiled = compile_behaviour(behaviour, press_triggers=PRESS_MAP)
    assert compiled.config["triggers"] == [{"platform": "state", "entity_id": KITCHEN, "to": "on"}]
