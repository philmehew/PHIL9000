"""Pure tests for presses.py: which device triggers are presses, and their ids."""

from __future__ import annotations

from custom_components.phil9000.presses import is_press_trigger, press_identity, slugify

# -- filtering ----------------------------------------------------------------


def test_press_like_triggers_are_observed():
    for trigger_type, subtype in [
        ("action", "toggle"),  # MQTT / Zigbee2MQTT remotes
        ("action", "press_middle"),
        ("button_short_press", "button_1"),  # ZHA, deconz
        ("button_long_press", "button_2"),
        ("remote_button_double_press", "dim_up"),
        ("single_tap", ""),
        ("double_tap", ""),
        ("shake", ""),
        ("rotate", ""),
        ("gesture_left", ""),
        ("button1_single", ""),  # Shelly-style
    ]:
        assert is_press_trigger(trigger_type, subtype), (trigger_type, subtype)


def test_state_and_sensor_triggers_are_not_presses():
    for trigger_type, subtype in [
        ("turned_on", ""),  # duplicates plain state changes
        ("turned_off", ""),
        ("changed_states", ""),
        ("is_on", ""),
        ("motion_detected", ""),
        ("occupancy", ""),
        ("temperature_high", ""),
        ("", ""),
    ]:
        assert not is_press_trigger(trigger_type, subtype), (trigger_type, subtype)


def test_pressure_is_a_word_match_so_the_domain_rule_must_veto_it() -> None:
    """The incident's shape (2026-12-13): a weather station's pressure sensor
    enumerates as a device trigger of type="pressure" — a word match for the
    "press" hint. The hints stay broad (they must keep matching real press
    kinds); the domain veto in IGNORED_TRIGGER_TYPE_DOMAINS is what retires
    sensing triggers, exercised end-to-end in tests/test_events.py."""
    from custom_components.phil9000.presses import IGNORED_TRIGGER_TYPE_DOMAINS

    assert is_press_trigger("pressure", "")
    assert "sensor" in IGNORED_TRIGGER_TYPE_DOMAINS


# -- identity ----------------------------------------------------------------


def test_mqtt_action_shape_is_one_entity_per_device():
    # Zigbee2MQTT names its native event entity the same way: one "action"
    # entity per remote, the subtype is the event type.
    assert press_identity("Front Room Remote", "action", "toggle") == (
        "event.front_room_remote_action",
        "toggle",
    )
    assert press_identity("Front Room Remote", "action", "press_middle") == (
        "event.front_room_remote_action",
        "press_middle",
    )


def test_button_per_subtype_shape():
    entity_id, event_type = press_identity("Desk Remote", "button_short_press", "button_1")
    assert entity_id == "event.desk_remote_button_1"
    assert event_type == "short_press"
    entity_id, event_type = press_identity("Desk Remote", "remote_button_long_hold", "dim_up")
    assert entity_id == "event.desk_remote_dim_up"
    assert event_type == "long_hold"


def test_identity_survives_ugly_names():
    entity_id, _ = press_identity("Sam's 5.1 Remote!!", "action", "toggle")
    assert entity_id == "event.sam_s_5_1_remote_action"
    # Nameless devices fall back to a stable placeholder.
    assert press_identity("", "action", "toggle")[0] == "event.device_action"
    assert slugify("  ---  ") == ""


def test_no_subtype_falls_back_to_type():
    entity_id, event_type = press_identity("Cube", "shake", "")
    assert entity_id == "event.cube_shake"
    assert event_type == "shake"
