"""Integration tests for the HA adapter: events → feed/ring/recording/services.

Nothing detects here: execution lives in Home Assistant, and the adapter
only feeds the activity feed,
the event ring and the teaching session. Refactor 2.5 split the two big
families out: device-trigger presses in tests/test_events.py, unload/
stop-flush/background-task regressions in tests/test_teardown.py — what
remains here is the cross-module smoke: subscriptions, services, capture
rules and event entities.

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
    ATTR_BEHAVIOUR_ID,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    DOMAIN,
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
from tests.helpers import (
    ACTION_DOMAIN,
    ACTION_SERVICE,
    ACTION_TARGET,
    KITCHEN,
    OFFICE,
    _fire_state_changed,
    capture_calls,
    end_of_work_day,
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
# that model). Execution lives in Home Assistant.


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
    user-facing gates now share learned.allowed_entities_for(). (The v0.20.1
    diet removed the one strict-observed author that used to sit here: the
    pre-draft CONFIRMED retry compiled without a reviewed draft; every
    Create now writes a draft the nightly gate authored.)"""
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
    assert runtime.behaviours["end_of_work_day"].status is BehaviourStatus.CONFIRMED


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
    """One firing of an event entity, as current HA fires it: the state IS
    the firing timestamp and the press kind rides in ``event_type`` (core
    retired the "event" bus event and ``async_fire``)."""
    from homeassistant.util import dt as dt_util

    hass.states.async_set(
        entity_id,
        dt_util.utcnow().isoformat(timespec="microseconds"),
        {"event_type": event_type},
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


async def test_event_presses_are_counted_once_per_firing(hass: HomeAssistant) -> None:
    """The state row IS the press: one firing = one feed row, and a
    restore-shaped row (state carries an OLD timestamp) is not a press."""
    await setup_entry(hass, data={CONF_ENTITIES: [BUTTON]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    feed: list[dict] = []
    runtime.activity_subscribers.append(feed.append)

    _fire_event(hass, BUTTON, "toggle")
    await hass.async_block_till_done()
    assert [r.get("event") for r in feed] == [True]

    # A startup restore re-writes yesterday's firing timestamp — the ring
    # must not resurrect it (and the press must not fire daily on restart).
    from homeassistant.util import dt as dt_util

    yesterday = dt_util.utcnow() - timedelta(days=1)
    hass.states.async_set(BUTTON, yesterday.isoformat(), {"event_type": "double"})
    await hass.async_block_till_done()
    assert [r.get("event") for r in feed] == [True]  # nothing added

    # Boundary the other way: a genuine firing on the same entity counts.
    _fire_event(hass, BUTTON, "double")
    await hass.async_block_till_done()
    assert [r["new_state"] for r in feed] == ["toggle", "double"]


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
    # The press kind is kept where it actually fires: an event entity's
    # state is the press timestamp, so `to:` is dead — the exact type
    # guards the run through a top-level event_type condition instead.
    assert "to" not in config["triggers"][0]
    guard = config["conditions"][0]["value_template"]
    assert "trigger.to_state.attributes.event_type" in guard
    assert '== "toggle"' in guard  # event types repeat: exact, not wildcarded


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
