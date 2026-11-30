"""Integration tests for the HA adapter: events → feed/ring/recording/services.

Since Phase 4 nothing detects here: confirmed rows become native automations
(see tests/test_conversion.py), and the adapter only feeds the activity feed,
the event ring and the teaching session.

These use pytest-homeassistant-custom-component (dev-only). The pure core
tests elsewhere run without Home Assistant. Shared harness helpers live in
tests/helpers.py.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.phil9000.automation_writer import automation_state
from custom_components.phil9000.const import (
    ATTR_BEHAVIOUR_ID,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    DOMAIN,
    OPTION_ANALYSIS_ENABLED,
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
from custom_components.phil9000.recording import direct_native_automation
from custom_components.phil9000.seed import end_of_work_day
from tests.helpers import (
    ACTION_DOMAIN,
    ACTION_SERVICE,
    ACTION_TARGET,
    KITCHEN,
    OFFICE,
    _fire_state_changed,
    capture_calls,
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


# -- observation: subscriptions decide what reaches the live feed ------------
# Phase 4 retired the detector: the feed is the observable proof of what
# the subscription model covers (the analysis digest and teaching share
# that model). Execution lives in Home Assistant, see tests/test_conversion.py.


async def test_events_for_unobserved_entities_ignored(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    feed: list[dict] = []
    hass.data[DOMAIN][entry.entry_id].activity_subscribers.append(feed.append)

    evening = datetime(2026, 11, 25, 17, 30, tzinfo=UTC)
    _fire_state_changed(hass, "binary_sensor.garage_presence", "on", "off", evening)
    _fire_state_changed(hass, KITCHEN, "off", "on", evening.replace(minute=32))
    await hass.async_block_till_done()

    assert [r["entity_id"] for r in feed] == [KITCHEN]


async def test_domain_subscription_observes_entities_not_listed(
    hass: HomeAssistant,
) -> None:
    # Subscribing to the binary_sensor domain must cover entities that were
    # never named in the config — including ones added after setup.
    entry = await setup_entry(hass, data={CONF_ENTITIES: ["binary_sensor"]})
    feed: list[dict] = []
    hass.data[DOMAIN][entry.entry_id].activity_subscribers.append(feed.append)

    await fire_evening(hass, day=25)  # Wednesday

    assert [r["entity_id"] for r in feed] == [OFFICE, KITCHEN]


async def test_excluded_entities_are_not_observed(
    hass: HomeAssistant,
) -> None:
    entry = await setup_entry(
        hass,
        data={CONF_ENTITIES: ["binary_sensor"], CONF_EXCLUDE_ENTITIES: [KITCHEN]},
    )
    feed: list[dict] = []
    hass.data[DOMAIN][entry.entry_id].activity_subscribers.append(feed.append)

    await fire_evening(hass, day=25)

    assert [r["entity_id"] for r in feed] == [OFFICE]


async def test_hidden_entities_not_observed_via_domain(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    entity_registry.async_get_or_create(
        "binary_sensor",
        "test",
        "office_presence",
        suggested_object_id="office_presence",
        hidden_by=er.RegistryEntryHider.INTEGRATION,
    )

    entry = await setup_entry(hass, data={CONF_ENTITIES: ["binary_sensor"]})
    feed: list[dict] = []
    hass.data[DOMAIN][entry.entry_id].activity_subscribers.append(feed.append)

    await fire_evening(hass, day=25)

    assert [r["entity_id"] for r in feed] == [KITCHEN]  # the hidden sensor is silent


# -- the engine is retired: live events drive nothing --------------------------


async def test_live_events_never_detect_tally_or_nudge(hass: HomeAssistant) -> None:
    """Phase 4: not CONFIRMED, not candidates — events move no behaviour.

    No detections, no action runs, no nudges and no occurrence tallying:
    the nightly's history digest is the occurrence source, and confirmed
    rows run natively in Home Assistant once converted.
    """
    actions = capture_calls(hass, ACTION_DOMAIN, ACTION_SERVICE)
    notifies = capture_calls(hass, "notify", "send_message")
    behaviour = end_of_work_day()  # CONFIRMED: the engine used to execute this
    behaviour.actions = [
        BehaviourAction(ACTION_DOMAIN, ACTION_SERVICE, ACTION_TARGET, {"note": "welcome home"})
    ]
    seed_behaviours(hass, behaviour)

    await setup_entry(hass, options={OPTION_NOTIFY_ENTITY: "notify.mobile_phone"})
    await fire_evening(hass, day=25)
    await fire_evening(hass, day=26)

    assert actions == []
    assert notifies == []
    assert reload_behaviours(hass)[0].occurrences == 0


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
    # The nightly's draft (D12): Create builds this exact stored config.
    from custom_components.phil9000 import learned

    behaviour.draft = learned.build_behaviour_draft(
        behaviour,
        allowed_entities={OFFICE, KITCHEN},
        service_exists=lambda domain, service: True,
    )
    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    seed_behaviours(hass, behaviour)

    await setup_entry(hass, options={OPTION_NOTIFY_ENTITY: "notify.mobile_phone"})
    # The pattern's entities exist so the exact-id subscription expands to
    # them (the whitelist the compiled automation is checked against). The
    # action target must exist too: HA resolves automation targets through
    # the state machine and skips calls to unknown entities.
    set_state(hass, OFFICE, "on")
    set_state(hass, KITCHEN, "off")
    set_state(hass, ACTION_TARGET, "off")
    await hass.async_block_till_done()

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
    assert rows[0].demo["occurrences_at_creation"] == 0  # nothing tallies live any more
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
    await flush_saves(hass)  # counts persist debounced, not per-firing
    assert native_rows(hass)[0].hits == 1


async def test_create_gate_allows_pattern_entities_not_currently_observed(
    hass: HomeAssistant, tmp_path
) -> None:
    """Review #4 F4 regression: the Create gate whitelisted observed ∪
    actions only, while the nightly authoring gate also carries the
    pattern's step entities. A candidate whose trigger entity had not
    republished a state since a restart therefore authored fine nightly
    and then refused at Create ("was never demonstrated or observed"). Both
    user-facing gates now share learned.allowed_entities_for(). The startup
    conversion gate, which compiles with no reviewed draft, deliberately
    stays strict on observed-only (see test_broken_rows_stay_with_a_reason)."""
    capture_calls(hass, ACTION_DOMAIN, ACTION_SERVICE)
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
    from custom_components.phil9000 import learned

    behaviour.draft = learned.build_behaviour_draft(
        behaviour,
        allowed_entities={OFFICE, KITCHEN},
        service_exists=lambda domain, service: True,
    )
    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    seed_behaviours(hass, behaviour)
    await setup_entry(hass)
    # OFFICE deliberately gets NO state: learned from it, but it has not
    # republished since the restart. The kitchen and the action target have.
    set_state(hass, KITCHEN, "off")
    set_state(hass, ACTION_TARGET, "off")
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CONFIRM_BEHAVIOUR,
        {ATTR_BEHAVIOUR_ID: "end_of_work_day"},
        blocking=True,
    )
    rows = native_rows(hass)
    assert len(rows) == 1
    assert rows[0].id == "end_of_work_day"
    assert automation_state(hass, "end_of_work_day")["missing"] is False


async def test_dismiss_service_marks_row_and_stops_nothing_else(hass: HomeAssistant) -> None:
    notifies = capture_calls(hass, "notify", "send_message")
    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    seed_behaviours(hass, behaviour)

    await setup_entry(hass, options={OPTION_NOTIFY_ENTITY: "notify.mobile_phone"})

    await hass.services.async_call(
        DOMAIN,
        SERVICE_DISMISS_BEHAVIOUR,
        {ATTR_BEHAVIOUR_ID: "end_of_work_day"},
        blocking=True,
    )
    assert reload_behaviours(hass)[0].status is BehaviourStatus.DISMISSED

    await fire_evening(hass, day=23)
    assert notifies == []
    # Nothing is tallied live any more (Phase 4), dismissed or not.
    assert reload_behaviours(hass)[0].occurrences == 0


async def test_confirm_service_refuses_dismissed_pattern(hass: HomeAssistant) -> None:
    """Dismissed is the nightly's memory: confirming it has no meaning."""
    behaviour = end_of_work_day(status=BehaviourStatus.DISMISSED)
    seed_behaviours(hass, behaviour)
    await setup_entry(hass)

    with pytest.raises(ServiceValidationError, match="dismissed"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CONFIRM_BEHAVIOUR,
            {ATTR_BEHAVIOUR_ID: "end_of_work_day"},
            blocking=True,
        )
    assert reload_behaviours(hass)[0].status is BehaviourStatus.DISMISSED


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
    entry = await setup_entry(hass)
    feed: list[dict] = []
    hass.data[DOMAIN][entry.entry_id].activity_subscribers.append(feed.append)

    evening = datetime(2026, 11, 25, 17, 30, tzinfo=UTC)
    # Attribute-only office event (state stays "off"), then the kitchen step:
    # attribute churn never reaches the feed.
    _fire_state_changed(hass, OFFICE, "off", "off", evening)
    _fire_state_changed(hass, KITCHEN, "off", "on", evening + timedelta(minutes=2))
    await hass.async_block_till_done()

    assert [r["entity_id"] for r in feed] == [KITCHEN]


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
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    subs_before = runtime.subscriptions
    feed: list[dict] = []
    runtime.activity_subscribers.append(feed.append)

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
    assert [r["entity_id"] for r in feed] == [KITCHEN]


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
        status=BehaviourStatus.CANDIDATE,
    )


async def test_event_firing_records_history(hass: HomeAssistant) -> None:
    seed_behaviours(hass, _press_behaviour())
    await setup_entry(hass, data={CONF_ENTITIES: [BUTTON, DESK]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    feed: list[dict] = []
    runtime.activity_subscribers.append(feed.append)

    _fire_event(hass, BUTTON, "toggle")
    _fire_state_changed(hass, DESK, "off", "on", datetime.now(UTC))
    await hass.async_block_till_done()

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

    # And direct (no-LLM) saving replays it: the exact press type + a simple action.
    runtime.recording.set_mode("action")
    _fire_state_changed(hass, DESK, "off", "on", datetime.now(UTC))
    await hass.async_block_till_done()
    config = direct_native_automation(runtime.recording)
    assert config["triggers"][0]["entity_id"] == BUTTON
    assert config["triggers"][0]["to"] == "toggle"  # event types repeat: exact, not wildcarded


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

    async def fake_attach(hass_, on_press):  # noqa: ANN001, ARG001
        number = 1 + sum(1 for entry_name in log if entry_name.startswith("attach"))
        if number == 2:
            await gate.wait()  # this scan is still mid-await when stop() runs
        log.append(f"attach{number}")
        return lambda: log.append(f"detach{number}")

    async def on_press(entity_id: str, event_type: str) -> None:  # noqa: ARG001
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


async def test_unload_flushes_buffered_events(hass: HomeAssistant) -> None:
    """F6 regression: presses buffered inside the 30s debounce window are
    flushed to disk on entry unload (which also runs on HA shutdown), not
    silently lost — and the pending timer is cancelled so it cannot fire
    against a runtime that is already being torn down."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.append(
        {
            "entity_id": "button.demo_press",
            "at": "2026-11-29T20:00:00+00:00",
            "old_state": None,
            "new_state": "press",
            "event": True,
        }
    )
    runtime.schedule_event_save(hass)
    assert runtime._event_save_pending is True
    assert runtime._event_save_cancel is not None

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert runtime._event_save_pending is False  # timer cancelled, not left pending

    from custom_components.phil9000.const import CONFIG_DIR, EVENT_RING_FILE
    from custom_components.phil9000.yaml_store import EventRingStore

    rows = EventRingStore(hass.config.path(CONFIG_DIR, EVENT_RING_FILE)).load()
    assert any(r["entity_id"] == "button.demo_press" for r in rows)


async def test_recording_saves_are_serialised(hass: HomeAssistant) -> None:
    """F3 regression: every capture fires its own save task and the LLM
    passes save too — without the recording lock two executor writes can
    interleave and an older snapshot can land last, losing the newest
    capture. The lock keeps saves one at a time."""
    import asyncio
    import threading
    import time

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()

    guard = threading.Lock()
    state = {"current": 0, "highest": 0}

    def counting_save(session: object) -> None:  # noqa: ARG001 — fake store
        with guard:
            state["current"] += 1
            state["highest"] = max(state["highest"], state["current"])
        time.sleep(0.03)  # hold the "disk" so an unlocked pair would overlap
        with guard:
            state["current"] -= 1

    runtime.recording_store.save = counting_save  # type: ignore[method-assign]
    await asyncio.gather(*(runtime.async_persist_recording(hass) for _ in range(3)))
    assert state["highest"] == 1


async def test_events_during_the_unload_window_are_ignored(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F1 regression: HA unsubscribes an entry's bus listeners only
    AFTER async_unload_entry returns (_async_process_on_unload), so a press
    arriving in that window re-captured into the just-flushed session and
    re-armed the save debounce against the popped runtime. Calling the
    integration's unload directly leaves the listeners subscribed — exactly
    the window HA produces. (Config dir isolated per the shared-testing_config
    convention.)"""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    runtime.recording.set_mode("trigger")
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    assert [i.entity_id for i in runtime.recording.triggers] == [OFFICE]

    from custom_components.phil9000 import async_unload_entry

    await async_unload_entry(hass, entry)
    await hass.async_block_till_done()

    # The bus listeners are still live: in the real flow HA removes them in
    # the step that follows. They must now be inert.
    set_state(hass, KITCHEN, "on")
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()

    assert [i.entity_id for i in runtime.recording.triggers] == [OFFICE]
    assert runtime._recording_save_pending is False
    assert runtime._event_save_pending is False


async def test_capture_persists_are_debounced(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F1: every press spawned an untracked fire-and-forget persist
    task HA shutdown could drop mid-write; the event ring's pattern — one
    debounced flush while pressing, stop-flush on unload — now covers
    captures too."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    runtime.recording.set_mode("trigger")
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    assert len(runtime.recording.triggers) == 1
    assert runtime._recording_save_pending is True  # one debounce, no task per press

    from custom_components.phil9000.const import CONFIG_DIR, RECORDING_FILE
    from custom_components.phil9000.yaml_store import RecordingStore

    recording_file = Path(hass.config.path(CONFIG_DIR, RECORDING_FILE))
    assert not recording_file.exists()  # a press writes nothing on its own

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert runtime._recording_save_pending is False  # unload cancelled the flush
    saved = RecordingStore(hass.config.path(CONFIG_DIR, RECORDING_FILE)).load()
    assert [i.entity_id for i in saved.triggers] == [OFFICE]  # …and wrote it itself


async def test_hit_counter_debounces_the_registry_write(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F8: every automation_triggered used to read-modify-write the
    whole native_automations.yaml — a chatty motion automation rewrote the
    registry file constantly. Counts bump in memory at once (the panel reads
    runtime rows) and hit the disk once, debounced."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    from custom_components.phil9000.models import NativeAutomationRecord

    runtime.native_automations.append(
        NativeAutomationRecord(id="nat-chatty", name="Chatty", source="learned")
    )
    # Map the automation entity to the row the same way Create does: the
    # registry entry's unique_id is the config item id.
    from homeassistant.helpers import entity_registry as er

    er.async_get(hass).async_get_or_create(
        "automation", "homeassistant", "nat-chatty", suggested_object_id="chatty"
    )
    native_file = Path(hass.config.path("phil9000", "native_automations.yaml"))

    for _ in range(3):  # a burst: motion three times in quick succession
        hass.bus.async_fire("automation_triggered", {"entity_id": "automation.chatty"})
    await hass.async_block_till_done()

    assert runtime.native_automations[0].hits == 3  # counted live
    assert not native_file.exists()  # not once per firing

    await flush_saves(hass)
    import yaml as yaml_mod

    rows = yaml_mod.safe_load(native_file.read_text(encoding="utf-8"))["automations"]
    assert next(r for r in rows if r["id"] == "nat-chatty")["hits"] == 3


async def test_commit_recording_persists_before_pushing(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F6: persist→push→snapshot was hand-written at six call
    sites; async_commit_recording owns the order now. Pinned contract: the
    disk already carries the change by the time subscribers receive the
    push, and the response snapshot matches."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    events: list[str] = []
    real_save = runtime.recording_store.save

    def spy_save(session: object) -> None:
        events.append("save")
        real_save(session)

    runtime.recording_store.save = spy_save  # type: ignore[method-assign]
    runtime.recording_subscribers.append(lambda _payload: events.append("push"))
    runtime.recording.notes = "ordered"

    snapshot = await runtime.async_commit_recording(hass)
    assert events == ["save", "push"]
    assert snapshot["notes"] == "ordered"


async def test_binary_lenient_store_files_never_block_setup(hass: HomeAssistant, tmp_path) -> None:
    """Review #6: UnicodeDecodeError escaped the lenient stores' catch, so a
    file saved as binary (a mangled copy is the classic) held the whole
    entry in NotReady — the opposite of "a damaged file is an empty
    store"."""
    native_env(hass, tmp_path)
    data_dir = Path(hass.config.path("phil9000"))
    data_dir.mkdir(parents=True)
    (data_dir / "analysis_log.yaml").write_bytes(b"\xff\xfebin")
    (data_dir / "events_ring.yaml").write_bytes(b"\x00\x01bin")
    entry = await setup_entry(hass)  # red pre-fix: setup does not complete
    from homeassistant.config_entries import ConfigEntryState

    assert entry.state is ConfigEntryState.LOADED


async def test_stopped_runtime_never_writes_after_the_stop_flush(
    hass: HomeAssistant, tmp_path
) -> None:
    """Review #6: task.cancel() cannot recall a coroutine past its last
    await — a late persist could land on top of the unload flush (or on
    top of what a reloaded entry writes). A stopped runtime is now
    write-frozen; only the stop-flush itself writes."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    assert await hass.config_entries.async_unload(entry.entry_id)

    # Anything still unwinding after the flush tries to save against the
    # popped runtime: it must be dropped, not dispatched.
    runtime.recording.notes = "scribbled after the stop flush"
    await runtime.async_persist_recording(hass)
    await runtime.async_persist_analysis_log(hass)
    text = Path(hass.config.path("phil9000", "recording.yaml")).read_text()
    assert "scribbled" not in text


async def test_unload_flush_writes_the_analysis_log(hass: HomeAssistant, tmp_path) -> None:
    """Review #8 F4: the stop-flush flushed events/recording/native/
    behaviours but not the analysis log, so lines written during the unload
    window (the busy-skip line, a run finishing in teardown) died with the
    runtime."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    log_path = Path(hass.config.path("phil9000", "analysis_log.yaml"))

    # A line written after setup, never otherwise persisted (writes happen
    # once per run, not per line).
    runtime.analysis_log.append(
        {"at": "2026-11-30T12:00:00+00:00", "level": "info", "message": "written in teardown"}
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert "written in teardown" in log_path.read_text()


async def test_analysis_log_persists_are_lock_serialised(hass: HomeAssistant, tmp_path) -> None:
    """Review #8 F4: every other store persists under its own lock; the
    analysis log had none, so a run's finally-persist could interleave with
    the busy-skip persist and land the older snapshot last — the torn-
    snapshot bug the store locks exist to stop."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    async with runtime._analysis_log_lock:  # red pre-fix: no such attribute
        task = hass.async_create_task(runtime.async_persist_analysis_log(hass))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()  # blocked behind the held lock
    await task
    assert task.exception() is None


async def test_ui_registration_recovers_after_a_partial_failure(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Review #5 F10: static-path and panel registration shared one try — if
    the panel step threw AFTER the path landed, nothing recorded that the
    path was registered, so every retry re-registered it, HA rejected the
    duplicate, and the sidebar panel never appeared without a full restart."""
    from homeassistant.components import panel_custom

    from custom_components.phil9000 import _async_ensure_ui

    calls = {"static": 0, "panel": 0}

    class FakeHttp:
        async def async_register_static_paths(self, configs: object) -> bool:
            calls["static"] += 1
            if calls["static"] > 1:
                raise RuntimeError("duplicate static path")  # HA's real response
            return True

    async def broken_panel(_hass: object, **_kwargs: object) -> None:
        calls["panel"] += 1
        raise RuntimeError("frontend hiccup")

    hass.config.components.add("http")
    hass.config.components.add("frontend")
    monkeypatch.setattr(hass, "http", FakeHttp(), raising=False)
    monkeypatch.setattr(panel_custom, "async_register_panel", broken_panel)

    assert await _async_ensure_ui(hass) is False
    assert calls == {"static": 1, "panel": 1}

    async def working_panel(_hass: object, **_kwargs: object) -> None:
        calls["panel"] += 1

    monkeypatch.setattr(panel_custom, "async_register_panel", working_panel)
    assert await _async_ensure_ui(hass) is True
    assert calls == {"static": 1, "panel": 2}  # the path was NOT re-registered


async def test_unload_cancels_background_tasks_before_flushing(
    hass: HomeAssistant, tmp_path, monkeypatch
) -> None:
    """Review #5 F2: the conversion and nightly tasks were fire-and-forget —
    they outlived the entry, kept persisting against the popped runtime and
    could land writes AFTER async_unload_entry's stop-flush. Background tasks
    are tracked on the runtime now, and the unload cancels them first."""
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.phil9000 import analysis as analysis_module

    native_env(hass, tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    landed = {"tail": 0}

    async def slow_nightly(
        _hass: HomeAssistant, _entry: object, _runtime: object, **_: object
    ) -> None:
        started.set()
        await release.wait()
        landed["tail"] += 1  # stand-in for the nightly's persist tail

    monkeypatch.setattr(analysis_module, "async_run_analysis", slow_nightly)
    entry = await setup_entry(hass, options={OPTION_ANALYSIS_ENABLED: True})
    runtime = hass.data[DOMAIN][entry.entry_id]

    async_fire_time_changed(hass, dt_util.now() + timedelta(days=2))
    # NO async_block_till_done here: the nightly task is deliberately
    # unfinished (that is the scenario) and the hass harness waits for it.
    await asyncio.wait_for(started.wait(), timeout=2)
    assert runtime.background_tasks  # the running nightly is tracked

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not runtime.background_tasks
    release.set()
    for _ in range(20):
        await asyncio.sleep(0.02)
        if landed["tail"]:
            break
    assert landed["tail"] == 0  # the cancelled run never reached its persist tail


async def test_unload_persists_the_recording_session(hass: HomeAssistant, tmp_path) -> None:
    """F8 regression: sensor captures persist via untracked fire-and-forget
    tasks, so unload (which also runs on HA shutdown) must flush the session
    itself — a crash or restart must not lose what the user demonstrated.

    Config dir goes to tmp_path (see the event-feed test note): the armed
    session this test leaves behind must not leak into other tests through
    the shared default testing_config dir.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    runtime.recording.set_mode("trigger")
    runtime.recording.capture(
        "trigger", OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    )
    # Deliberately NOT running any save task first: only the unload flush
    # can get this capture to disk.

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.phil9000.const import CONFIG_DIR, RECORDING_FILE
    from custom_components.phil9000.yaml_store import RecordingStore

    saved = RecordingStore(hass.config.path(CONFIG_DIR, RECORDING_FILE)).load()
    assert [i.entity_id for i in saved.triggers] == [OFFICE]


async def test_recording_push_carries_the_request_snapshot_exactly(
    hass: HomeAssistant, tmp_path
) -> None:
    """F3 regression: the live push used to skip proposal_revises while
    record_status included it — two tabs could disagree about one card after
    a refine staged a revision of a live automation. One builder now backs
    both paths. (Config dir isolated: the parked proposal below must not
    leak through the unload flush into other tests.)"""
    from custom_components.phil9000.models import NativeAutomationRecord

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="nat-push1", name="TV pause light", source="recorded", demo={"entities": [OFFICE]}
        ),
    )
    runtime.recording.proposal = {"native": True, "automation_id": "nat-push1"}
    runtime.recording.proposal_id = "nat-push1"

    received: list[dict] = []
    runtime.recording_subscribers.append(received.append)
    runtime.push_recording()

    assert received[0]["proposal_revises"] == "TV pause light"
    assert received == [runtime.recording_snapshot()]


async def test_persistence_swallows_non_os_errors(hass: HomeAssistant) -> None:
    """F7 regression: safe_dump can raise YAMLError/TypeError, not only
    OSError — the OSError-only persist paths let a poisoned dict escape into
    a websocket handler or the capture loop. All seven persist sites
    (behaviours, native persist/upsert/remove, recording, ring, analysis
    log) now share the guarded-save policy."""
    from custom_components.phil9000.models import NativeAutomationRecord

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    def explode(_rows: object) -> None:
        raise TypeError("cannot represent an object")

    runtime.store.save = explode  # type: ignore[method-assign]
    await runtime.async_persist_behaviours(hass)
    runtime.native_store.save = explode  # type: ignore[method-assign]
    await runtime.async_persist_native(hass)
    await runtime.async_upsert_native(
        hass, NativeAutomationRecord(id="nat-guard", name="guard", source="recorded")
    )
    # Nothing raised; the in-memory mutation applied despite the failed save.
    assert any(r.id == "nat-guard" for r in runtime.native_automations)
    runtime.recording_store.save = explode  # type: ignore[method-assign]
    await runtime.async_persist_recording(hass)
    runtime.event_store.save = explode  # type: ignore[method-assign]
    await runtime.async_flush_events(hass)
    await runtime.async_remove_native(hass, "nat-guard")
    # Same here: the row is gone from memory, and the poisoned save stayed
    # logged — a YAMLError/TypeError never reaches the caller (websocket
    # native_delete flows through this path).
    assert not any(r.id == "nat-guard" for r in runtime.native_automations)
    runtime.analysis_log_store.save = explode  # type: ignore[method-assign]

    await runtime.async_persist_analysis_log(hass)
