"""Integration tests for the HA adapter: events → engine → actions/services.

These use pytest-homeassistant-custom-component (dev-only). The pure core
tests elsewhere run without Home Assistant. Shared harness helpers live in
tests/helpers.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.phil9000.automation_writer import automation_state
from custom_components.phil9000.const import (
    ATTR_ACTIONS,
    ATTR_BEHAVIOUR_ID,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    DOMAIN,
    EVENT_BEHAVIOUR_DETECTED,
    OPTION_NOTIFY_ENTITY,
    SERVICE_CONFIRM_BEHAVIOUR,
    SERVICE_DISMISS_BEHAVIOUR,
    SERVICE_RUN_ANALYSIS,
)
from custom_components.phil9000.models import (
    Behaviour,
    BehaviourAction,
    BehaviourStatus,
    BehaviourStep,
)
from custom_components.phil9000.recording import direct_behaviour
from custom_components.phil9000.seed import end_of_work_day
from tests.helpers import (
    ACTION_DOMAIN,
    ACTION_SERVICE,
    ACTION_TARGET,
    KITCHEN,
    OFFICE,
    _fire_state_changed,
    capture_calls,
    capture_events,
    fire_evening,
    flush_saves,
    native_env,
    native_rows,
    reload_behaviours,
    seed_behaviours,
    set_state,
    setup_entry,
)


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


# -- confirmed behaviours: event + action execution -------------------------


async def test_confirmed_behaviour_fires_event_and_runs_actions(
    hass: HomeAssistant,
) -> None:
    actions = capture_calls(hass, ACTION_DOMAIN, ACTION_SERVICE)
    behaviour = end_of_work_day()  # seeded as CONFIRMED
    behaviour.actions = [
        BehaviourAction(ACTION_DOMAIN, ACTION_SERVICE, ACTION_TARGET, {"note": "welcome home"})
    ]
    seed_behaviours(hass, behaviour)
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await setup_entry(hass)
    await fire_evening(hass, day=25)  # Wednesday

    assert len(detections) == 1
    event = detections[0]
    assert event[ATTR_BEHAVIOUR_ID] == "end_of_work_day"
    assert len(event[ATTR_ACTIONS]) == 1

    assert len(actions) == 1
    assert actions[0].data["note"] == "welcome home"
    assert actions[0].data["entity_id"] == ACTION_TARGET  # target merged in

    await flush_saves(hass)  # occurrence bumps persist on a debounce
    assert reload_behaviours(hass)[0].occurrences == 1


async def test_events_for_unobserved_entities_ignored(hass: HomeAssistant) -> None:
    behaviour = end_of_work_day()
    seed_behaviours(hass, behaviour)
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await setup_entry(hass)

    evening = datetime(2026, 11, 25, 17, 30, tzinfo=UTC)
    _fire_state_changed(hass, "binary_sensor.garage_presence", "on", "off", evening)
    _fire_state_changed(hass, KITCHEN, "off", "on", evening.replace(minute=32))
    await hass.async_block_till_done()

    assert detections == []


async def test_domain_subscription_observes_entities_not_listed(
    hass: HomeAssistant,
) -> None:
    # Subscribing to the binary_sensor domain must cover entities that were
    # never named in the config — including ones added after setup.
    seed_behaviours(hass, end_of_work_day())
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await setup_entry(hass, data={CONF_ENTITIES: ["binary_sensor"]})
    await fire_evening(hass, day=25)  # Wednesday

    assert len(detections) == 1


async def test_excluded_entity_stops_the_sequence(
    hass: HomeAssistant,
) -> None:
    seed_behaviours(hass, end_of_work_day())
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await setup_entry(
        hass,
        data={CONF_ENTITIES: ["binary_sensor"], CONF_EXCLUDE_ENTITIES: [KITCHEN]},
    )
    await fire_evening(hass, day=25)

    assert detections == []


async def test_hidden_entities_not_observed_via_domain(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    seed_behaviours(hass, end_of_work_day())
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)
    entity_registry.async_get_or_create(
        "binary_sensor",
        "test",
        "office_presence",
        suggested_object_id="office_presence",
        hidden_by=er.RegistryEntryHider.INTEGRATION,
    )

    await setup_entry(hass, data={CONF_ENTITIES: ["binary_sensor"]})
    await fire_evening(hass, day=25)

    assert detections == []  # the hidden office sensor breaks the sequence


# -- candidate behaviours: nudges, never actions -----------------------------


async def test_candidate_nudges_once_and_never_fires(hass: HomeAssistant) -> None:
    actions = capture_calls(hass, ACTION_DOMAIN, ACTION_SERVICE)
    notifies = capture_calls(hass, "notify", "send_message")
    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    behaviour.actions = [BehaviourAction(ACTION_DOMAIN, ACTION_SERVICE, ACTION_TARGET, {})]
    seed_behaviours(hass, behaviour)
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await setup_entry(hass, options={OPTION_NOTIFY_ENTITY: "notify.mobile_phone"})

    await fire_evening(hass, day=23)  # Monday: first sighting
    assert detections == []
    assert actions == []
    assert len(notifies) == 1
    assert "end_of_work_day" in notifies[0].data["message"]
    assert notifies[0].data["entity_id"] == "notify.mobile_phone"

    await fire_evening(hass, day=24)  # Tuesday: second sighting, no repeat nudge
    assert detections == []
    assert actions == []
    assert len(notifies) == 1
    await flush_saves(hass)  # occurrence bumps persist on a debounce
    assert reload_behaviours(hass)[0].occurrences == 2


# -- confirm / dismiss services ----------------------------------------------


async def test_confirm_service_creates_native_automation(hass: HomeAssistant, tmp_path) -> None:
    """Phase 3 parity: confirming a candidate creates a native automation.

    The engine row is gone (behaviours.yaml empties), the registry gains a
    ``learned`` row carrying the pattern as evidence, Home Assistant builds
    the automation — and a real state-machine sequence runs it, bumping the
    panel's hit counter. No ``phil9000_behaviour_detected`` event: HA traces
    replace the engine's evidence.
    """
    actions = capture_calls(hass, ACTION_DOMAIN, ACTION_SERVICE)
    capture_calls(hass, "notify", "send_message")
    behaviour = Behaviour(
        id="end_of_work_day",
        name="End of work day",
        description="Office off, then kitchen on shortly after.",
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=300),
        ],
        status=BehaviourStatus.CANDIDATE,
    )
    behaviour.actions = [BehaviourAction(ACTION_DOMAIN, ACTION_SERVICE, ACTION_TARGET, {})]
    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    seed_behaviours(hass, behaviour)
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await setup_entry(hass, options={OPTION_NOTIFY_ENTITY: "notify.mobile_phone"})
    # The pattern's entities exist so the exact-id subscription expands to
    # them (the whitelist the compiled automation is checked against). The
    # action target must exist too: HA resolves automation targets through
    # the state machine and skips calls to unknown entities.
    set_state(hass, OFFICE, "on")
    set_state(hass, KITCHEN, "off")
    set_state(hass, ACTION_TARGET, "off")
    await hass.async_block_till_done()

    # A sighting before confirming: the engine still tallies candidates.
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    set_state(hass, KITCHEN, "on")
    await hass.async_block_till_done()
    assert detections == []
    await flush_saves(hass)
    assert reload_behaviours(hass)[0].occurrences == 1

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CONFIRM_BEHAVIOUR,
        {ATTR_BEHAVIOUR_ID: "end_of_work_day"},
        blocking=True,
    )
    assert reload_behaviours(hass) == []  # the engine row left for HA
    rows = native_rows(hass)
    assert len(rows) == 1
    assert rows[0].id == "end_of_work_day"
    assert rows[0].source == "learned"
    assert rows[0].demo["kind"] == "pattern"
    assert rows[0].demo["occurrences_at_creation"] == 1
    ha_state = automation_state(hass, "end_of_work_day")
    assert ha_state["missing"] is False
    assert ha_state["enabled"] is True

    # Reset, then replay through the real state machine.
    set_state(hass, KITCHEN, "off")
    await hass.async_block_till_done()
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    set_state(hass, KITCHEN, "on")
    await hass.async_block_till_done()

    assert len(actions) == 1  # HA ran the compiled automation
    assert detections == []  # the engine no longer participates
    assert native_rows(hass)[0].hits == 1


async def test_dismiss_service_stops_events_and_nudges(hass: HomeAssistant) -> None:
    notifies = capture_calls(hass, "notify", "send_message")
    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    seed_behaviours(hass, behaviour)
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await setup_entry(hass, options={OPTION_NOTIFY_ENTITY: "notify.mobile_phone"})

    await hass.services.async_call(
        DOMAIN,
        SERVICE_DISMISS_BEHAVIOUR,
        {ATTR_BEHAVIOUR_ID: "end_of_work_day"},
        blocking=True,
    )
    assert reload_behaviours(hass)[0].status is BehaviourStatus.DISMISSED

    await fire_evening(hass, day=23)
    assert detections == []
    assert notifies == []
    # Occurrences keep tallying for the record, but nothing else happens.
    await flush_saves(hass)  # occurrence bumps persist on a debounce
    assert reload_behaviours(hass)[0].occurrences == 1


async def test_status_services_reject_unknown_behaviour_id(
    hass: HomeAssistant,
) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CONFIRM_BEHAVIOUR,
            {ATTR_BEHAVIOUR_ID: "no_such_behaviour"},
            blocking=True,
        )


def test_services_yaml_matches_registered_services() -> None:
    """services.yaml (loaded by the HA frontend) stays in sync with the code."""
    from pathlib import Path

    from homeassistant.util.yaml import load_yaml_dict

    path = Path(__file__).resolve().parent.parent / ("custom_components/phil9000/services.yaml")
    declared = load_yaml_dict(str(path))
    assert set(declared) == {
        SERVICE_CONFIRM_BEHAVIOUR,
        SERVICE_DISMISS_BEHAVIOUR,
        SERVICE_RUN_ANALYSIS,
    }
    for name, service in declared.items():
        if name == SERVICE_RUN_ANALYSIS:
            continue  # takes no fields
        assert "fields" in service and "behaviour_id" in service["fields"]


# -- attribute filtering and the live activity feed ---------------------------


async def test_attribute_only_changes_are_not_observed(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())  # CONFIRMED
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)
    await setup_entry(hass)

    evening = datetime(2026, 11, 25, 17, 30, tzinfo=UTC)
    # Attribute-only office event (state stays "off"), then the kitchen step:
    # no observation, so the sequence must not match.
    _fire_state_changed(hass, OFFICE, "off", "off", evening)
    _fire_state_changed(hass, KITCHEN, "off", "on", evening + timedelta(minutes=2))
    await hass.async_block_till_done()

    assert detections == []
    assert reload_behaviours(hass)[0].occurrences == 0


async def test_activity_subscribers_receive_live_rows(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    rows: list[dict] = []
    runtime.activity_subscribers.append(rows.append)

    await fire_evening(hass, day=25)

    assert [(r["entity_id"], r["new_state"]) for r in rows] == [
        (OFFICE, "off"),
        (KITCHEN, "on"),
    ]
    assert rows[0]["old_state"] == "on"


async def test_subscription_changes_apply_in_place_without_reload(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())  # CONFIRMED
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    subs_before = runtime.subscriptions

    # A data-only change (what the panel's mute button does): the listener
    # swaps Subscriptions on the live runtime instead of reloading the entry.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_EXCLUDE_ENTITIES: [OFFICE]}
    )
    await hass.async_block_till_done()

    assert hass.data[DOMAIN][entry.entry_id] is runtime  # not reloaded
    assert runtime.subscriptions is not subs_before
    assert not runtime.subscriptions.matches(OFFICE)
    assert runtime.subscriptions.matches(KITCHEN)

    # The swap is effective immediately: the muted entity stops being observed.
    await fire_evening(hass, day=25)
    assert detections == []


async def test_services_reject_non_admin_users(hass: HomeAssistant, hass_read_only_user) -> None:
    """Amending via services is admin-only; internal (userless) calls pass."""
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)

    payloads = {
        SERVICE_CONFIRM_BEHAVIOUR: {"behaviour_id": "end_of_work_day"},
        SERVICE_DISMISS_BEHAVIOUR: {"behaviour_id": "end_of_work_day"},
        SERVICE_RUN_ANALYSIS: {},
    }
    for service, data in payloads.items():
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                service,
                data,
                blocking=True,
                context=Context(user_id=hass_read_only_user.id),
            )

    runtime = hass.data[DOMAIN][entry.entry_id]
    assert runtime.engine.behaviours["end_of_work_day"].status is BehaviourStatus.CONFIRMED


async def test_occurrence_saves_are_debounced_and_deduplicate(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)

    await fire_evening(hass, day=23)
    await fire_evening(hass, day=24)
    await hass.async_block_till_done()

    # Counters moved in memory but the file write is deferred (and collapses
    # the two bumps into one save, not one per match).
    assert reload_behaviours(hass)[0].occurrences == 0

    await flush_saves(hass)
    assert reload_behaviours(hass)[0].occurrences == 2


async def test_detection_payload_has_no_attribute_bloat(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)
    events = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)

    await fire_evening(hass, day=23)
    await hass.async_block_till_done()

    assert events, "expected a detection event"
    matched = events[0]["matched"]
    assert matched and "attributes" not in matched[0]  # dropped as dead weight
    assert "entity_id" in matched[0] and "new_state" in matched[0]


# -- recording capture rules ---------------------------------------------------


async def test_recording_captures_observed_triggers_and_any_actions(
    hass: HomeAssistant,
) -> None:
    """Trigger mode mirrors the feed; action mode also takes unobserved devices."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()  # the phpc config dir is shared; start from nothing
    runtime.recording.set_mode("trigger")

    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    _fire_state_changed(
        hass, "light.unwatched", "off", "on", datetime(2026, 11, 25, 18, 0, 30, tzinfo=UTC)
    )  # not observed: not feed content, not a trigger
    _fire_state_changed(
        hass, KITCHEN, "unavailable", "on", datetime(2026, 11, 25, 18, 1, tzinfo=UTC)
    )  # availability noise is never a demonstration
    await hass.async_block_till_done()
    assert [i.entity_id for i in runtime.recording.triggers] == [OFFICE]

    runtime.recording.set_mode("action")
    _fire_state_changed(
        hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC)
    )  # the point of action mode: unobserved target devices count too
    _fire_state_changed(
        hass, OFFICE, "on", "off", datetime(2026, 11, 25, 18, 3, tzinfo=UTC)
    )  # but sensing domains are never a demonstrated action
    await hass.async_block_till_done()
    assert [i.entity_id for i in runtime.recording.actions] == ["switch.desk"]

    # Nothing armed: plain events are not captured.
    runtime.recording.set_mode("off")
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 4, tzinfo=UTC))
    await hass.async_block_till_done()
    assert len(runtime.recording.triggers) == 1


async def test_action_capture_never_leaks_into_detection(hass: HomeAssistant) -> None:
    """Capturing an excluded entity must not hand it to the engine."""
    seed_behaviours(hass, end_of_work_day())  # CONFIRMED office→off ⇒ kitchen→on
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE], CONF_EXCLUDE_ENTITIES: [KITCHEN]})
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]

    runtime.recording.clear()  # shared phpc config dir: known starting state
    runtime.recording.set_mode("action")
    await fire_evening(hass, day=25)  # office observed, kitchen excluded
    _fire_state_changed(
        hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 30, tzinfo=UTC)
    )  # a capturable unobserved target: still must not reach the engine
    await hass.async_block_till_done()

    assert detections == []  # the excluded step never reached the engine
    # Sensing domains (office, kitchen) are no longer captured as actions at
    # all; the capturable one proves capture still happens without detection.
    assert [i.entity_id for i in runtime.recording.actions] == ["switch.desk"]


async def test_recording_survives_entry_reload(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()  # shared phpc config dir: known starting state
    runtime.recording.set_mode("trigger")
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    runtime.recording.notes = "weekday demo"
    await runtime.async_persist_recording(hass)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    restored = hass.data[DOMAIN][entry.entry_id]
    assert restored.recording.mode == "trigger"
    assert [i.entity_id for i in restored.recording.triggers] == [OFFICE]
    assert restored.recording.notes == "weekday demo"


# -- event entities (buttons, remotes) ----------------------------------------

BUTTON = "event.bedside_button"
DESK = "switch.desk"


def _fire_event(hass: HomeAssistant, entity_id: str, event_type: str) -> None:
    """One firing of an event entity, as HA fires it."""
    hass.bus.async_fire(
        "event", {"entity_id": entity_id, "event_type": event_type, "event_data": {}}
    )


def _press_behaviour() -> Behaviour:
    return Behaviour(
        id="press-then-desk",
        name="Bedside button wakes the desk",
        steps=[
            BehaviourStep(BUTTON, "toggle"),
            BehaviourStep(DESK, "on", max_gap_seconds=120),
        ],
        status=BehaviourStatus.CONFIRMED,
    )


async def test_event_firing_detects_and_records_history(hass: HomeAssistant) -> None:
    seed_behaviours(hass, _press_behaviour())
    await setup_entry(hass, data={CONF_ENTITIES: [BUTTON, DESK]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)
    feed: list[dict] = []
    runtime.activity_subscribers.append(feed.append)

    _fire_event(hass, BUTTON, "toggle")
    _fire_state_changed(hass, DESK, "off", "on", datetime.now(UTC))
    await hass.async_block_till_done()

    assert len(detections) == 1
    assert [r["new_state"] for r in feed] == ["toggle", "on"]
    assert feed[0]["event"] is True and feed[0]["old_state"] is None
    # The ring holds the press for the feed's history and the analysis digest.
    assert [r["entity_id"] for r in runtime.event_rows] == [BUTTON]

    await flush_saves(hass)
    ring_file = Path(hass.config.path("phil9000", "events_ring.yaml"))
    assert ring_file.exists()


async def test_unobserved_event_entities_are_ignored(hass: HomeAssistant) -> None:
    await setup_entry(hass, data={CONF_ENTITIES: [DESK]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests

    _fire_event(hass, "event.someones_camera", "motion")
    await hass.async_block_till_done()
    assert runtime.event_rows == []


async def test_event_state_rows_do_not_double_count_presses(hass: HomeAssistant) -> None:
    """Event entities also write state rows — the bus listener owns them."""
    await setup_entry(hass, data={CONF_ENTITIES: [BUTTON]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    feed: list[dict] = []
    runtime.activity_subscribers.append(feed.append)

    _fire_state_changed(hass, BUTTON, "unknown", "toggle", datetime.now(UTC))
    await hass.async_block_till_done()
    assert feed == []  # the state path contributes nothing

    _fire_event(hass, BUTTON, "toggle")
    await hass.async_block_till_done()
    assert [r.get("event") for r in feed] == [True]


async def test_event_ring_survives_reload(hass: HomeAssistant) -> None:
    await setup_entry(hass, data={CONF_ENTITIES: [BUTTON]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests

    _fire_event(hass, BUTTON, "single")
    await hass.async_block_till_done()
    await flush_saves(hass)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    restored = hass.data[DOMAIN][entry.entry_id]
    assert [r["new_state"] for r in restored.event_rows] == ["single"]


async def test_recording_captures_presses(hass: HomeAssistant) -> None:
    """A recorded press becomes an exact event-type step, no wildcard fudge."""
    await setup_entry(hass, data={CONF_ENTITIES: [BUTTON, DESK]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()  # the phpc config dir is shared between tests
    runtime.recording.set_mode("trigger")

    _fire_event(hass, BUTTON, "toggle")
    await hass.async_block_till_done()
    captured = runtime.recording.triggers
    assert [(i.entity_id, i.from_state, i.to_state) for i in captured] == [(BUTTON, None, "toggle")]

    # And direct (no-LLM) saving replays it: press step + a simple action.
    runtime.recording.set_mode("action")
    _fire_state_changed(hass, DESK, "off", "on", datetime.now(UTC))
    await hass.async_block_till_done()
    behaviour = direct_behaviour(runtime.recording)
    assert behaviour.steps[0].entity_id == BUTTON
    assert behaviour.steps[0].to_state == "toggle"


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


async def test_trigger_presses_skipped_for_native_event_devices(
    hass: HomeAssistant, monkeypatch
) -> None:
    """A device with real event entities is owned by the bus listener."""
    from homeassistant.helpers import entity_registry as er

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
