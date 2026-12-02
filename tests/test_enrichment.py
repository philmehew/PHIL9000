"""The v0.20.0 enrichment contract: parse, merge, contain.

The demonstration is compiled deterministically; the LLM's only writing
surface is the small JSON add-on these tests pin down. Triggers are copied,
never authored — parse refuses the reach for them, merge cannot touch them,
and containment proves the skeleton survived the fold.
"""

from custom_components.phil9000.proposal import (
    containment_errors,
    merge_enrichment,
    parse_enrichment,
)

DEVICE_TRIGGER = {
    "platform": "device",
    "domain": "mqtt",
    "device_id": "deadbeef",
    "type": "button_short_press",
    "subtype": "button_1",
    "id": "d1",
}
STATE_TRIGGER = {"platform": "state", "entity_id": "binary_sensor.office", "to": "on"}
TAUGHT_ACTION = {"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}
SKELETON = {
    "triggers": [DEVICE_TRIGGER, STATE_TRIGGER],
    "conditions": [{"condition": "time", "after": "17:00"}],
    "actions": [TAUGHT_ACTION],
    "mode": "queued",
}


# -- parse_enrichment: the schema is a contract -------------------------------


def test_parse_accepts_a_wellformed_add_on() -> None:
    payload = {
        "alias": "Evening desk",
        "description": "Desk light on when the office button is pressed evenings.",
        "conditions": [{"condition": "sun", "after": "sunset"}],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.desk"}}],
    }
    enrichment, errors = parse_enrichment(payload)
    assert errors == []
    assert enrichment["alias"] == "Evening desk"
    assert enrichment["conditions"] == [{"condition": "sun", "after": "sunset"}]


def test_parse_accepts_a_bare_name_only_reply() -> None:
    enrichment, errors = parse_enrichment({"alias": "Morning", "description": ""})
    assert errors == []
    assert enrichment["conditions"] == []
    assert enrichment["actions"] == []


def test_parse_refuses_a_reply_reaching_for_the_triggers() -> None:
    """`triggers` is not in the schema — reaching for it is refused, loudly."""
    enrichment, errors = parse_enrichment({"triggers": [STATE_TRIGGER], "actions": [TAUGHT_ACTION]})
    assert enrichment == {}
    assert any("triggers" in error for error in errors)


def test_parse_refuses_malformed_entries_and_types() -> None:
    malformed: list[object] = [
        "not a dict at all",
        {"alias": 7},
        {"conditions": {"condition": "time"}},
        {"conditions": ["turn the lights on"]},
        {"actions": [{}]},
    ]
    for payload in malformed:
        enrichment, errors = parse_enrichment(payload)
        assert enrichment == {}, payload
        assert errors, payload


def test_parse_refuses_an_overstuffed_or_unserialisable_reply() -> None:
    # The boundary one step further out than one garnish: more entries than
    # the cap (and a value JSON cannot carry, which the size check would miss).
    _, errors = parse_enrichment({"actions": [{"action": "a.b"}] * 11})
    assert any("at most" in error for error in errors)
    _, errors = parse_enrichment({"description": "x" * 5000})
    assert any("too large" in error for error in errors)
    _, errors = parse_enrichment({"alias": {"nested": (1, 2)}})
    assert any("string" in error or "JSON" in error for error in errors)


# -- merge_enrichment: a garnish never displaces the meal ----------------------


def test_merge_keeps_triggers_and_appends_after_the_demonstrated_parts() -> None:
    extra_condition = {"condition": "state", "entity_id": "person.phil", "state": "home"}
    extra_action = {"action": "media_player.turn_on", "target": {"entity_id": "media_player.tv"}}
    merged = merge_enrichment(
        SKELETON,
        {
            "alias": "",
            "description": "",
            "conditions": [extra_condition],
            "actions": [extra_action],
        },
    )
    assert merged["triggers"] == SKELETON["triggers"]
    assert merged["mode"] == "queued"
    # Demonstrated first, enrichment after: the taught action is not displaced.
    assert merged["actions"] == [TAUGHT_ACTION, extra_action]
    assert merged["conditions"][0] == {"condition": "time", "after": "17:00"}
    assert merged["conditions"][1] == extra_condition


# -- containment_errors: the skeleton must survive verbatim --------------------


def test_containment_passes_the_merged_config_and_extras() -> None:
    merged = merge_enrichment(
        SKELETON,
        {
            "alias": "",
            "description": "",
            "conditions": [{"condition": "sun", "after": "sunset"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.desk"}}],
        },
    )
    merged["actions"].append({"delay": "00:05:00"})
    assert containment_errors(merged, SKELETON) == []


def test_containment_refuses_an_altered_or_dropped_trigger() -> None:
    """The dead-shape class: swapping the device trigger for a state trigger
    on the synthesized press name — the exact bug — is refused."""
    tampered = {
        "triggers": [
            {"platform": "state", "entity_id": "event.beehive_button_action"},
            STATE_TRIGGER,
        ],
        "conditions": SKELETON["conditions"],
        "actions": [TAUGHT_ACTION],
    }
    errors = containment_errors(tampered, SKELETON)
    assert any("button_short_press" in e or "deadbeef" in e for e in errors)

    dropped = {**tampered, "triggers": [STATE_TRIGGER]}
    errors = containment_errors(dropped, SKELETON)
    assert any("binary_sensor.office" not in e for e in errors)  # the device one is named


def test_containment_refuses_a_dropped_demonstrated_action() -> None:
    stripped = {**SKELETON, "actions": [{"action": "light.turn_on"}]}
    errors = containment_errors(stripped, SKELETON)
    assert any("demonstrated action" in e for e in errors)


def test_containment_refuses_an_altered_skeleton_condition() -> None:
    narrowed = {
        **SKELETON,
        "conditions": [{"condition": "time", "after": "18:00"}],
    }
    assert containment_errors(narrowed, SKELETON) != []
