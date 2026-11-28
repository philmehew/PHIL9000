"""Pre-release sweep, pinned: the household model's real answers to ten
teaching demonstrations (weekday/time/state/numeric/template conditions,
delays, service data), replayed deterministically through the whole chain:

whitelist validation → HA's own schema validation → write to
automations.yaml → HA builds the entity. The two clock-proof scenarios
also get their trigger replayed to prove the automation really executes.

Source: one-off sweep against the local qwen3.8-flash-next endpoint; 10/10
passed extraction and the whitelist validator, so these are verbatim model
output (YAML dicts), not hand-written ideals.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.phil9000.automation_validate import (
    automation_entities,
    validate_native_automation,
)
from custom_components.phil9000.automation_writer import (
    async_set_automation,
    automation_state,
)
from custom_components.phil9000.const import CONF_ENTITIES
from tests.helpers import (
    KITCHEN,
    OFFICE,
    capture_calls,
    set_state,
    setup_entry,
)


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Load custom_components for every test in this module."""


APPLE_TV = "media_player.front_room_appletv"
BIG_LIGHT = "light.front_room_big_light"

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]

# (name, extra entities to observe, config as the model wrote it)
SCENARIOS: list[tuple[str, list[str], dict[str, Any]]] = [
    (
        "weekday morning desk",
        ["switch.desk"],
        {
            "triggers": [{"platform": "state", "entity_id": OFFICE, "to": "on"}],
            "conditions": [{"condition": "time", "weekday": WEEKDAYS}],
            "actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}],
            "mode": "single",
        },
    ),
    (
        "evening handoff",
        ["light.kitchen"],
        {
            "triggers": [
                {"platform": "state", "entity_id": OFFICE, "to": "off"},
                {"platform": "state", "entity_id": KITCHEN, "to": "on"},
            ],
            "conditions": [{"condition": "time", "weekday": WEEKDAYS, "after": "17:00:00"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
            "mode": "single",
        },
    ),
    (
        "aircon off when room empty",
        ["switch.aircon"],
        {
            "triggers": [
                {"platform": "state", "entity_id": "binary_sensor.lounge_motion", "to": "off"}
            ],
            "conditions": [
                {
                    "condition": "template",
                    "value_template": "{{ is_state('switch.aircon', 'on') }}",
                }
            ],
            "actions": [
                {"delay": "00:10:00"},
                {"action": "switch.turn_off", "target": {"entity_id": "switch.aircon"}},
            ],
            "mode": "single",
        },
    ),
    (
        "sunset hallway",
        ["light.hallway", "sun.sun"],
        {
            "triggers": [{"platform": "state", "entity_id": "sun.sun", "to": "below_horizon"}],
            "conditions": [{"condition": "time", "before": "23:00:00"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.hallway"}}],
            "mode": "single",
        },
    ),
    (
        "weekend TV pause light",
        ["light.front_room", "media_player.front_room"],
        {
            "triggers": [
                {"platform": "state", "entity_id": "media_player.front_room", "to": "idle"}
            ],
            "conditions": [{"condition": "time", "weekday": ["sat", "sun"]}],
            "actions": [
                {
                    "action": "light.turn_on",
                    "target": {"entity_id": "light.front_room"},
                    "data": {"brightness_pct": 30, "color_temp_kelvin": 2700},
                }
            ],
            "mode": "single",
        },
    ),
    (
        "weekday vacuum",
        ["vacuum.robot", "sensor.vacuum_battery"],
        {
            "triggers": [{"platform": "state", "entity_id": KITCHEN, "to": "on"}],
            "conditions": [
                {"condition": "time", "weekday": WEEKDAYS, "after": "09:00:00"},
                {
                    "condition": "numeric_state",
                    "entity_id": "sensor.vacuum_battery",
                    "above": 80,
                },
            ],
            "actions": [{"action": "vacuum.start", "target": {"entity_id": "vacuum.robot"}}],
            "mode": "single",
        },
    ),
    (
        "office occupied and desk dark",
        ["light.office"],
        {
            "triggers": [{"platform": "state", "entity_id": OFFICE, "to": "on"}],
            "conditions": [{"condition": "state", "entity_id": "light.office", "state": "off"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.office"}}],
            "mode": "single",
        },
    ),
    (
        "bedtime button scene",
        ["light.bedside", "event.bedside_button"],
        {
            "triggers": [{"platform": "state", "entity_id": "event.bedside_button"}],
            "actions": [
                {
                    "action": "light.turn_on",
                    "target": {"entity_id": "light.bedside"},
                    "data": {"brightness_pct": 20, "transition": 3},
                }
            ],
            "mode": "single",
        },
    ),
    (
        "heater on cold mornings",
        ["switch.heater", "sensor.bedroom_temperature"],
        {
            "triggers": [{"platform": "state", "entity_id": "sensor.bedroom_temperature"}],
            "conditions": [{"condition": "time", "after": "06:00:00", "before": "22:00:00"}],
            "actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.heater"}}],
            "mode": "single",
        },
    ),
    (
        "desk power down at end of day",
        ["switch.desk"],
        {
            "triggers": [{"platform": "state", "entity_id": OFFICE, "to": "off"}],
            "conditions": [{"condition": "time", "weekday": WEEKDAYS, "after": "17:00:00"}],
            "actions": [
                {"delay": "00:30:00"},
                {"action": "switch.turn_off", "target": {"entity_id": "switch.desk"}},
            ],
            "mode": "single",
        },
    ),
    (
        # Verbatim live proposal (v0.15.0): two-way demo, and the dual
        # trigger/platform keys HA refuses — normalisation must remove them
        # before the build.
        "apple tv toggle",
        [APPLE_TV, BIG_LIGHT],
        {
            "triggers": [
                {
                    "trigger": "state",
                    "platform": "state",
                    "entity_id": APPLE_TV,
                    "to": "paused",
                },
                {
                    "trigger": "state",
                    "platform": "state",
                    "entity_id": APPLE_TV,
                    "to": "playing",
                },
            ],
            "conditions": [],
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
                                {
                                    "action": "light.turn_on",
                                    "target": {"entity_id": BIG_LIGHT},
                                }
                            ],
                        },
                        {
                            "conditions": [
                                {
                                    "condition": "template",
                                    "value_template": "{{ trigger.to_state.state == 'playing' }}",
                                }
                            ],
                            "sequence": [
                                {
                                    "action": "light.turn_off",
                                    "target": {"entity_id": BIG_LIGHT},
                                }
                            ],
                        },
                    ]
                }
            ],
            "mode": "single",
        },
    ),
]


async def test_sweep_appletv_toggle_replays_both_ways(hass: HomeAssistant, tmp_path) -> None:
    """The live Apple TV proposal: paused → lamp on, playing → lamp off.

    Through validate first: the model's duplicate trigger/platform keys must
    normalise away, or HA would refuse the whole thing.
    """
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [APPLE_TV, BIG_LIGHT]})
    on_calls = capture_calls(hass, "light", "turn_on")
    off_calls = capture_calls(hass, "light", "turn_off")
    name, _extra, config = SCENARIOS[10]
    report = validate_native_automation(
        config,
        allowed_entities={APPLE_TV, BIG_LIGHT},
        service_exists=hass.services.has_service,
    )
    assert report.ok and report.adjusted  # the normaliser acted
    assert all("trigger" not in t for t in report.config["triggers"])
    await async_set_automation(hass, {"id": "rec-appletv", "alias": name, **report.config})
    await hass.async_block_till_done()

    set_state(hass, APPLE_TV, "paused")
    await hass.async_block_till_done()
    assert len(on_calls) == 1 and not off_calls
    set_state(hass, APPLE_TV, "playing")
    await hass.async_block_till_done()
    assert len(off_calls) == 1 and len(on_calls) == 1
    # unchanged state → no retrigger, no double action
    set_state(hass, APPLE_TV, "playing")
    await hass.async_block_till_done()
    assert len(off_calls) == 1


def _native_env(hass: HomeAssistant, tmp_path) -> None:  # noqa: ANN001
    """Config dir (standard include layout) for the automation component."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "configuration.yaml").write_text("automation: !include automations.yaml\n")
    (config_dir / "automations.yaml").write_text("[]\n")
    hass.config.config_dir = str(config_dir)


def _service_exists(hass: HomeAssistant):  # noqa: ANN001
    return hass.services.has_service


async def test_sweep_configs_all_build_in_home_assistant(hass: HomeAssistant, tmp_path) -> None:
    """Ten real model answers: whitelist → HA schema → written → HA builds it.

    One hass, ten automations: also proves repeated targeted reloads (one per
    Create) never wedge the automation domain.
    """
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    observed = sorted({e for _, extra, _ in SCENARIOS for e in extra} | {OFFICE, KITCHEN})
    await setup_entry(hass, data={CONF_ENTITIES: observed})
    for domain, service in (
        ("switch", "turn_on"),
        ("switch", "turn_off"),
        ("light", "turn_on"),
        ("light", "turn_off"),
        ("vacuum", "start"),
    ):
        capture_calls(hass, domain, service)

    for index, (name, extra, config) in enumerate(SCENARIOS):
        allowed = automation_entities(config) | set(extra) | {OFFICE, KITCHEN, "sun.sun"}
        report = validate_native_automation(
            config,
            allowed_entities=allowed,
            service_exists=_service_exists(hass),
        )
        assert report.ok, f"{name}: whitelist refused: {report.errors}"
        item_id = f"rec-sweep{index:02d}"
        await async_set_automation(hass, {"id": item_id, "alias": name, **report.config})
        state = automation_state(hass, item_id)
        assert not state["missing"], f"{name}: HA could not build the automation"
        assert state["enabled"] is True


async def test_sweep_office_dark_replays_live(hass: HomeAssistant, tmp_path) -> None:
    """Clock-proof scenario #7: enter a dark office, the REAL automation
    switches the light on — conditions evaluated by HA, not us."""
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, "light.office"]})
    calls = capture_calls(hass, "light", "turn_on")
    name, _extra, config = SCENARIOS[6]
    await async_set_automation(hass, {"id": "rec-sweep7", "alias": name, **config})
    await hass.async_block_till_done()

    set_state(hass, "light.office", "off")
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    # HA's target resolution hands the action a resolved LIST of entities.
    assert [c.data["entity_id"] for c in calls] == [["light.office"]]

    # Occupied-but-lit: the state condition now blocks it.
    calls.clear()
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    set_state(hass, "light.office", "on")
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    assert calls == []


async def test_sweep_button_scene_replays_with_data(hass: HomeAssistant, tmp_path) -> None:
    """Clock-proof scenario #8: the button press runs the scene with the
    model's service data intact (dim 20 %, 3 s fade)."""
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: ["light.bedside", "event.bedside_button"]})
    calls = capture_calls(hass, "light", "turn_on")
    set_state(hass, "event.bedside_button", "initial")
    await hass.async_block_till_done()
    name, _extra, config = SCENARIOS[7]
    await async_set_automation(hass, {"id": "rec-sweep8", "alias": name, **config})
    await hass.async_block_till_done()

    set_state(hass, "event.bedside_button", "toggle")
    await hass.async_block_till_done()
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == ["light.bedside"]
    assert calls[0].data["brightness_pct"] == 20
    assert calls[0].data["transition"] == 3
