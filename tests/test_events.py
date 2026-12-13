"""Device-trigger presses into the ingest pipeline (split from test_integration).

MQTT/Z2M remotes without event entities: the attached-trigger watch, the
unload-window guard and the press-is-not-an-action rule. Feed/subscription
and teardown regressions live in the sibling files (refactor 2.5).

These use pytest-homeassistant-custom-component (dev-only).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.phil9000.const import (
    CONF_ENTITIES,
    DOMAIN,
)
from tests.helpers import (
    setup_entry,
)


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


# -- legacy device-trigger presses (MQTT/Z2M remotes without event entities) --


async def _make_remote(hass: HomeAssistant) -> str:
    """A device of a not-loaded integration, named like the real thing."""
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mqtt_entry = MockConfigEntry(domain="mqtt", entry_id="mqtt_entry")
    mqtt_entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id="mqtt_entry", identifiers={("mqtt", "remote1")}
    )
    registry.async_update_device(device.id, name_by_user="Front Room Remote")
    return device.id


async def test_legacy_trigger_presses_reach_the_pipeline(hass: HomeAssistant, monkeypatch) -> None:
    """The attach-at-startup path: a fired trigger lands in ring, feed, engine."""
    import custom_components.phil9000.device_triggers as press_watcher

    device_id = await _make_remote(hass)
    attached: dict = {}

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": "toggle",
                }
            ]
        }

    async def fake_attach(hass_, config, action, trigger_info):  # noqa: ANN001, ARG001
        attached["fire"] = action
        return lambda: attached.pop("fire", None)

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)
    monkeypatch.setattr(press_watcher.device_trigger_platform, "async_attach_trigger", fake_attach)

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests

    assert "fire" in attached, "the remote's action trigger should have been attached"
    feed: list[dict] = []
    runtime.activity_subscribers.append(feed.append)

    await attached["fire"]()
    await hass.async_block_till_done()

    assert [r["entity_id"] for r in runtime.event_rows] == ["event.front_room_remote_action"]
    assert feed[0]["new_state"] == "toggle"
    assert feed[0]["event"] is True
    # The trigger config that FIRED this press survives into the runtime map
    # and the ring row: the only shape a created automation can compile from.
    assert runtime.press_triggers == {
        ("event.front_room_remote_action", "toggle"): {
            "platform": "device",
            "domain": "mqtt",
            "device_id": device_id,
            "type": "action",
            "subtype": "toggle",
        }
    }
    assert runtime.event_rows[0]["device_trigger"] == {
        "platform": "device",
        "domain": "mqtt",
        "device_id": device_id,
        "type": "action",
        "subtype": "toggle",
    }


async def test_legacy_press_carries_trigger_config_into_the_demo(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Capture keeps the block: the recorded trigger row is buildable as a
    device trigger, not just nameable as a synthesized id."""
    import custom_components.phil9000.device_triggers as press_watcher

    device_id = await _make_remote(hass)
    attached: dict = {}

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": "toggle",
                }
            ]
        }

    async def fake_attach(hass_, config, action, trigger_info):  # noqa: ANN001, ARG001
        attached["fire"] = action
        attached["config"] = config
        return lambda: None

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)
    monkeypatch.setattr(press_watcher.device_trigger_platform, "async_attach_trigger", fake_attach)

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    runtime.recording.set_mode("trigger")

    await attached["fire"]()
    await hass.async_block_till_done()
    assert runtime.recording.triggers[0].trigger_config == {
        "platform": "device",
        "domain": "mqtt",
        "device_id": device_id,
        "type": "action",
        "subtype": "toggle",
    }


async def test_device_trigger_press_dropped_during_the_unload_window(
    hass: HomeAssistant,
) -> None:
    """Review #8 F1: the device-trigger press path missed the stopped guard
    its two bus siblings have — a press arriving after async_unload_entry
    set the flag re-captured into the popped runtime and re-armed the
    event-save debounce against it."""
    from custom_components.phil9000 import _handle_trigger_press

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests

    # Positive control: while the runtime is live, the press lands.
    await _handle_trigger_press(hass, runtime, "event.front_room_remote_action", "toggle")
    assert len(runtime.event_rows) == 1

    runtime.stopped = True  # what async_unload_entry does before anything else
    await _handle_trigger_press(hass, runtime, "event.front_room_remote_action", "hold")
    assert len(runtime.event_rows) == 1  # dropped: no capture into the popped runtime


async def test_press_watch_rescan_cannot_reattach_after_stop(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Review #8 F1: _rescan scheduled _attach through an untracked task, so
    a rescan armed before unload could re-attach triggers AFTER stop() had
    detached — leaving live press listeners on a torn-down runtime."""
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    import custom_components.phil9000.device_triggers as press_watcher

    gate = asyncio.Event()
    log: list[str] = []

    async def fake_attach(hass_, on_press, _on_specs=None):  # noqa: ANN001, ARG001
        number = 1 + sum(1 for entry_name in log if entry_name.startswith("attach"))
        if number == 2:
            await gate.wait()  # this scan is still mid-await when stop() runs
        log.append(f"attach{number}")
        return (lambda: log.append(f"detach{number}")), {}

    async def on_press(entity_id: str, event_type: str, trigger_config: dict) -> None:  # noqa: ARG001
        return None

    monkeypatch.setattr(press_watcher, "async_attach_presses", fake_attach)

    stop = await press_watcher.async_start_press_watch(hass, on_press)
    assert log == ["attach1"]

    # Arm the debounced rescan and let its untracked task start and block.
    hass.bus.async_fire("device_registry_updated")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    stop()  # the unload path: detaches everything attached so far
    assert log == ["attach1", "detach1"]

    gate.set()  # the in-flight scan finishes — it must undo itself
    await hass.async_block_till_done()
    assert log == ["attach1", "detach1", "attach2", "detach2"]


async def test_trigger_presses_skipped_for_native_event_devices(
    hass: HomeAssistant, monkeypatch
) -> None:
    """A device with real event entities is owned by the state listener —
    attaching its device triggers too would double every press."""

    import custom_components.phil9000.device_triggers as press_watcher

    device_id = await _make_remote(hass)
    er.async_get(hass).async_get_or_create(
        "event",
        "mqtt",
        "unique_action_1",
        device_id=device_id,
        suggested_object_id="front_room_remote_action",
    )

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": "toggle",
                }
            ]
        }

    attach_calls: list = []

    async def fake_attach(hass_, config, action, trigger_info):  # noqa: ANN001, ARG001
        attach_calls.append(config)
        return lambda: None

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)
    monkeypatch.setattr(press_watcher.device_trigger_platform, "async_attach_trigger", fake_attach)

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    assert attach_calls == []


async def test_state_triggers_are_never_attached(hass: HomeAssistant, monkeypatch) -> None:
    """turned_on/changed_states triggers would duplicate plain state changes."""
    import custom_components.phil9000.device_triggers as press_watcher

    device_id = await _make_remote(hass)

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "changed_states",
                    "subtype": "",
                },
                {
                    # HA core's button domain: one per button.* entity,
                    # fires on state restore — must never attach (v0.10.0
                    # regression: 213 "buttons" and a startup press wave).
                    "platform": "device",
                    "domain": "button",
                    "device_id": device_id,
                    "entity_id": "button.front_room_remote_identify",
                    "type": "pressed",
                },
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": "press_middle",
                },
            ]
        }

    attached: list = []

    async def fake_attach(hass_, config, action, trigger_info):  # noqa: ANN001, ARG001
        attached.append(config)
        return lambda: None

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)
    monkeypatch.setattr(press_watcher.device_trigger_platform, "async_attach_trigger", fake_attach)

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    assert [c["type"] for c in attached] == ["action"]


async def test_sensing_domain_triggers_are_never_attached(
    hass: HomeAssistant, monkeypatch
) -> None:
    """A weather station's pressure sensor must never reach attach (2026-12-13).

    HA core's sensor device-trigger platform offers one trigger per sensor
    *device class*, so the station enumerates type="pressure" — a word match
    for the "press" hint. Attaching it fails on every startup AND every
    debounced rescan (~2000 log lines in three days on the live box), and its
    state changes are already observed by the state listener anyway. The
    domain veto lives in presses.IGNORED_TRIGGER_TYPE_DOMAINS.
    """
    import custom_components.phil9000.device_triggers as press_watcher

    device_id = await _make_remote(hass)

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    # The incident's exact shape: a sensor device-class
                    # trigger whose type word-matches "press".
                    "platform": "device",
                    "domain": "sensor",
                    "device_id": device_id,
                    "entity_id": "a1b2c3d4e5f6",
                    "type": "pressure",
                },
                {
                    "platform": "device",
                    "domain": "binary_sensor",
                    "device_id": device_id,
                    "entity_id": "6f5e4d3c2b1a",
                    "type": "humidity",
                },
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": "toggle",
                },
            ]
        }

    attached: list = []

    async def fake_attach(hass_, config, action, trigger_info):  # noqa: ANN001, ARG001
        attached.append(config)
        return lambda: None

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)
    monkeypatch.setattr(press_watcher.device_trigger_platform, "async_attach_trigger", fake_attach)

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    assert [c["domain"] for c in attached] == ["mqtt"]


async def test_attach_failures_log_one_line_per_pass_not_one_per_trigger(
    hass: HomeAssistant, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The spam half of the 2026-12-13 incident: a permanently un-attachable
    trigger retried on every startup and every debounced registry rescan must
    cost ONE warning line per pass, not one per failure — with the identities
    still named so the breakage stays triageable."""
    import logging

    import custom_components.phil9000.device_triggers as press_watcher

    device_id = await _make_remote(hass)

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": subtype,
                }
                for subtype in ("toggle", "press")
            ]
        }

    async def fake_attach(hass_, config, action, trigger_info):  # noqa: ANN001, ARG001
        raise ValueError(f"Unknown entity '{config.get('entity_id')}'")

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)
    monkeypatch.setattr(press_watcher.device_trigger_platform, "async_attach_trigger", fake_attach)

    with caplog.at_level(logging.WARNING, logger="custom_components.phil9000.device_triggers"):
        await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
        warnings = [r for r in caplog.records if "could not attach" in r.getMessage()]
        assert len(warnings) == 1, caplog.text
        assert "2 device trigger(s)" in warnings[0].getMessage()
        # Both identities named once — the count is loud, the detail triageable.
        assert warnings[0].getMessage().count("front_room_remote_action") == 2

        # A rescan repeats the pass: still exactly one NEW line, not two more.
        # (caplog.at_level above is scoped to the first pass; records from the
        # un-scoped rescan land at the default level, so re-enter here.)
        from homeassistant.util import dt as dt_util
        from pytest_homeassistant_custom_component.common import async_fire_time_changed

        with caplog.at_level(logging.WARNING, logger="custom_components.phil9000.device_triggers"):
            hass.bus.async_fire("device_registry_updated")
            await hass.async_block_till_done()
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
            await hass.async_block_till_done()

    warnings = [r for r in caplog.records if "could not attach" in r.getMessage()]
    assert len(warnings) == 2, caplog.text


# -- native event entities: their firings ARE state changes (HA 2026) ---------


async def test_native_event_press_ingests_from_state(hass: HomeAssistant) -> None:
    """A fresh event-entity state row is the press: kind from the attribute.

    The "event" bus event is gone from core — this is the only route left,
    and it is what makes native Z2M/ZHA buttons observable again.
    """
    from homeassistant.util import dt as dt_util

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()

    hass.states.async_set(
        "event.front_room_remote_action",
        dt_util.utcnow().isoformat(timespec="microseconds"),
        {"event_type": "toggle"},
    )
    await hass.async_block_till_done()
    assert [(r["entity_id"], r["new_state"], r["event"]) for r in runtime.event_rows] == [
        ("event.front_room_remote_action", "toggle", True)
    ]


async def test_enum_event_type_ingests_as_plain_text(hass: HomeAssistant, tmp_path) -> None:
    """HA hands enum values through as str subclasses: the backup integration's
    ``event.*`` entity publishes ``CreateBackupState.IN_PROGRESS`` in its
    ``event_type`` attribute. A StrEnum passes the ``isinstance(kind, str)``
    guard, but PyYAML cannot represent a subclass instance — so ONE such ring
    row made every later ring save fail, and the ring silently stopped
    persisting for days (live box 2026-12-09: ``cannot represent an object
    <CreateBackupState.IN_PROGRESS>``). The press ingest coerces to the base
    type; the boundary is the store round-trip, asserted here.
    """
    from enum import StrEnum

    from homeassistant.util import dt as dt_util

    from custom_components.phil9000.yaml_store import EventRingStore

    class CreateBackupState(StrEnum):
        IN_PROGRESS = "in_progress"

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()

    hass.states.async_set(
        "event.backup_automatic_backup",
        dt_util.utcnow().isoformat(timespec="microseconds"),
        {"event_type": CreateBackupState.IN_PROGRESS},
    )
    await hass.async_block_till_done()

    assert [r["new_state"] for r in runtime.event_rows] == ["in_progress"]
    assert type(runtime.event_rows[0]["new_state"]) is str  # not the StrEnum

    # The boundary: a row the ring holds must persist, or every save after it
    # fails (the store is the only thing the enum actually broke).
    store = EventRingStore(tmp_path / "events_ring.yaml")
    store.save(list(runtime.event_rows))
    assert [r["new_state"] for r in store.load()] == ["in_progress"]


async def test_restored_event_state_is_not_a_press(hass: HomeAssistant) -> None:
    """A startup restore re-writes an OLD firing timestamp — yesterday's
    button press must not re-enter the ring (or a demo) every restart."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()

    yesterday = dt_util.utcnow() - timedelta(days=1)
    hass.states.async_set(
        "event.front_room_remote_action", yesterday.isoformat(), {"event_type": "toggle"}
    )
    await hass.async_block_till_done()
    assert runtime.event_rows == []

    # Boundary the other way: a genuine firing on the same entity still
    # counts — the discriminator rejects stale state, not the press itself.
    hass.states.async_set(
        "event.front_room_remote_action",
        dt_util.utcnow().isoformat(timespec="microseconds"),
        {"event_type": "toggle"},
    )
    await hass.async_block_till_done()
    assert [r["new_state"] for r in runtime.event_rows] == ["toggle"]


async def test_event_state_without_kind_is_not_a_press(hass: HomeAssistant) -> None:
    """Boundary: an event row whose attribute is missing/malformed is skipped,
    not ingested with a None kind."""
    from homeassistant.util import dt as dt_util

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()

    hass.states.async_set(
        "event.front_room_remote_action",
        dt_util.utcnow().isoformat(timespec="microseconds"),
        {},
    )
    await hass.async_block_till_done()
    assert runtime.event_rows == []


async def test_press_is_not_a_demonstrated_action(hass: HomeAssistant, monkeypatch) -> None:
    """Armed for actions, a button firing must not pollute the capture list."""
    import custom_components.phil9000.device_triggers as press_watcher

    device_id = await _make_remote(hass)
    attached: dict = {}

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    "platform": "device",
                    "domain": "mqtt",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": "toggle",
                }
            ]
        }

    async def fake_attach(hass_, config, action, trigger_info):  # noqa: ANN001, ARG001
        attached["fire"] = action
        return lambda: None

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)
    monkeypatch.setattr(press_watcher.device_trigger_platform, "async_attach_trigger", fake_attach)

    await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()

    # Trigger mode: the press belongs (this is the v0.9/v0.10 feature).
    runtime.recording.set_mode("trigger")
    await attached["fire"]()
    await hass.async_block_till_done()
    assert [i.entity_id for i in runtime.recording.triggers] == ["event.front_room_remote_action"]

    # Action mode: a press is not something the automation could replay.
    runtime.recording.set_mode("action")
    await attached["fire"]()
    await hass.async_block_till_done()
    assert runtime.recording.actions == []
