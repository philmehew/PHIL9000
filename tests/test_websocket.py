"""Websocket API tests (Milestone 4): the frontend's data surface."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant

from custom_components.phil9000 import analysis
from custom_components.phil9000.const import (
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    DOMAIN,
    EVENT_BEHAVIOUR_DETECTED,
    OPTION_AGENT_ID,
    OPTION_AI_ENABLED,
)
from custom_components.phil9000.models import BehaviourStatus
from custom_components.phil9000.seed import end_of_work_day
from tests.helpers import (
    KITCHEN,
    OFFICE,
    _fire_state_changed,
    capture_calls,
    capture_events,
    fire_evening,
    flush_saves,
    reload_behaviours,
    seed_behaviours,
    setup_entry,
)

pytest.importorskip("pytest_homeassistant_custom_component")


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


async def _send(client, msg_id: int, payload: dict) -> dict:
    await client.send_json({"id": msg_id, **payload})
    return await client.receive_json()


async def test_behaviours_list_confirm_and_evidence(hass: HomeAssistant, hass_ws_client) -> None:
    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    seed_behaviours(hass, behaviour)
    # The sensor entities exist, so the (exact-id) subscription expands to them.
    hass.states.async_set(OFFICE, "on")
    hass.states.async_set(KITCHEN, "off")
    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)
    await setup_entry(hass)

    client = await hass_ws_client(hass)

    # List: the candidate is visible with its steps, not yet confirmed.
    out = await _send(client, 1, {"type": "phil9000/behaviours"})
    assert out["success"] is True
    assert out["result"]["observed_entities"] == sorted(
        [OFFICE, KITCHEN]
    )  # exact-id subscription expanded
    listed = out["result"]["behaviours"][0]
    assert listed["id"] == "end_of_work_day"
    assert listed["status"] == "candidate"
    assert len(listed["steps"]) == 2
    assert listed["last_detection"] is None

    # Confirm via websocket: persisted, and a later match fires with evidence.
    out = await _send(
        client,
        2,
        {
            "type": "phil9000/set_status",
            "behaviour_id": "end_of_work_day",
            "status": "confirmed",
        },
    )
    assert out["success"] is True
    assert reload_behaviours(hass)[0].status is BehaviourStatus.CONFIRMED

    await fire_evening(hass, day=25)  # Wednesday
    assert len(detections) == 1

    out = await _send(client, 3, {"type": "phil9000/behaviours"})
    listed = out["result"]["behaviours"][0]
    assert listed["status"] == "confirmed"
    assert listed["occurrences"] == 1
    evidence = listed["last_detection"]
    assert evidence is not None
    assert len(evidence["observations"]) == 2
    assert evidence["observations"][0]["entity_id"] == "binary_sensor.office_presence"


async def test_set_actions_persists_and_next_detection_uses_them(
    hass: HomeAssistant, hass_ws_client
) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)

    client = await hass_ws_client(hass)
    out = await _send(
        client,
        1,
        {
            "type": "phil9000/set_actions",
            "behaviour_id": "end_of_work_day",
            "actions": [
                {
                    "domain": "tts",
                    "service": "speak",
                    "entity_id": "tts.home_assistant_cloud",
                    "data": {"message": "welcome home"},
                },
                {"domain": "switch", "service": "turn_off", "entity_id": "switch.desk"},
            ],
        },
    )
    assert out["success"] is True

    reloaded = reload_behaviours(hass)[0]
    assert len(reloaded.actions) == 2
    assert reloaded.actions[0].data == {"message": "welcome home"}
    # entity_id defaulted in the schema
    assert reloaded.actions[1].entity_id == "switch.desk"

    detections = capture_events(hass, EVENT_BEHAVIOUR_DETECTED)
    await fire_evening(hass, day=25)
    assert len(detections) == 1
    assert len(detections[0]["actions"]) == 2


async def test_websocket_error_paths(hass: HomeAssistant, hass_ws_client) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    # Unknown behaviour id -> not_found error.
    out = await _send(
        client,
        1,
        {
            "type": "phil9000/set_status",
            "behaviour_id": "nope",
            "status": "confirmed",
        },
    )
    assert out["success"] is False
    assert out["error"]["code"] == "not_found"
    assert "nope" in out["error"]["message"]

    # Invalid status value -> rejected by the command schema.
    out = await _send(
        client,
        2,
        {
            "type": "phil9000/set_status",
            "behaviour_id": "end_of_work_day",
            "status": "autopilot",
        },
    )
    assert out["success"] is False


# -- activity feed ------------------------------------------------------------


async def test_activity_hint_when_no_recorder(hass: HomeAssistant, hass_ws_client) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    out = await _send(client, 1, {"type": "phil9000/activity"})
    assert out["success"] is True
    assert out["result"]["items"] == []
    assert "recorder" in out["result"]["hint"]


async def test_activity_returns_feed_rows(hass: HomeAssistant, hass_ws_client, monkeypatch) -> None:
    seed_behaviours(hass, end_of_work_day())
    hass.states.async_set(OFFICE, "off")
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    captured: dict = {}
    rows = [
        {
            "entity_id": OFFICE,
            "at": "2026-11-22T17:30:00+00:00",
            "old_state": "on",
            "new_state": "off",
        }
    ]

    async def fake_fetch(hass_arg, entity_ids, limit):  # noqa: ANN001
        captured["entity_ids"] = entity_ids
        captured["limit"] = limit
        return rows

    monkeypatch.setattr(analysis, "async_fetch_activity", fake_fetch)
    out = await _send(client, 1, {"type": "phil9000/activity"})
    assert out["success"] is True
    assert out["result"]["items"] == rows
    assert captured["entity_ids"] == sorted([OFFICE])
    assert captured["limit"] == 1000  # full-size feed: week window, cap 1000 rows
    # Diagnostics the panel renders under the heading.
    assert out["result"]["observed"] == 1
    assert out["result"]["window_hours"] == analysis.ACTIVITY_LOOKBACK_HOURS
    assert out["result"]["observed_entities"] == sorted([OFFICE])


async def test_subscribe_activity_pushes_live_rows(hass: HomeAssistant, hass_ws_client) -> None:
    behaviour = end_of_work_day()  # CONFIRMED, so we also see the detection path
    seed_behaviours(hass, behaviour)
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    await client.send_json({"id": 7, "type": "phil9000/subscribe_activity"})
    out = await client.receive_json()
    assert out["success"] is True

    await fire_evening(hass, day=25)

    push = await client.receive_json()
    assert push["id"] == 7 and push["type"] == "event"
    assert push["event"]["entity_id"] == OFFICE
    assert push["event"]["old_state"] == "on"
    assert push["event"]["new_state"] == "off"

    push = await client.receive_json()
    assert push["event"]["entity_id"] == KITCHEN
    assert push["event"]["new_state"] == "on"

    # Attribute-only changes are not activity: a follow-up request must come
    # back next, with no queued push before it.
    _fire_state_changed(hass, OFFICE, "off", "off", datetime(2026, 11, 25, 17, 40, tzinfo=UTC))
    await hass.async_block_till_done()
    await client.send_json({"id": 8, "type": "phil9000/behaviours"})
    out = await client.receive_json()
    assert out["id"] == 8 and out["success"] is True


async def test_live_rows_skip_availability_transitions(hass: HomeAssistant, hass_ws_client) -> None:
    """Any transition to/from unavailable/unknown is device bookkeeping."""
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    await client.send_json({"id": 7, "type": "phil9000/subscribe_activity"})
    out = await client.receive_json()
    assert out["success"] is True

    _fire_state_changed(hass, OFFICE, "unavailable", "on", datetime(2026, 11, 25, 8, 0, tzinfo=UTC))
    _fire_state_changed(hass, KITCHEN, "unknown", "off", datetime(2026, 11, 25, 8, 0, tzinfo=UTC))
    _fire_state_changed(
        hass, OFFICE, "on", "unavailable", datetime(2026, 11, 25, 8, 30, tzinfo=UTC)
    )
    # A real change among the noise still pushes.
    _fire_state_changed(hass, OFFICE, "on", "off", datetime(2026, 11, 25, 9, 0, tzinfo=UTC))
    await hass.async_block_till_done()

    push = await client.receive_json()
    assert push["id"] == 7 and push["event"]["new_state"] == "off"

    # Nothing else queued: next message is our request's response.
    await client.send_json({"id": 8, "type": "phil9000/behaviours"})
    out = await client.receive_json()
    assert out["id"] == 8 and out["success"] is True


# -- run_analysis and rename --------------------------------------------------


async def test_run_analysis_ws_error_and_result(
    hass: HomeAssistant, hass_ws_client, monkeypatch
) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    # No recorder in the harness -> friendly error, not a crash.
    out = await _send(client, 1, {"type": "phil9000/run_analysis"})
    assert out["success"] is False
    assert "recorder" in out["error"]["message"]

    async def fake_run(hass_arg, entry, runtime, **kwargs):  # noqa: ANN001
        assert kwargs.get("trigger") == "manual"
        return {"refined": ["Refined one"], "new": ["Brand new"]}

    monkeypatch.setattr(analysis, "async_run_analysis", fake_run)
    out = await _send(client, 2, {"type": "phil9000/run_analysis"})
    assert out["success"] is True
    assert out["result"] == {"refined": ["Refined one"], "new": ["Brand new"]}


async def test_analysis_log_ws_fetch_and_live_push(hass: HomeAssistant, hass_ws_client) -> None:
    from custom_components.phil9000.analysis import _log_run

    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log.clear()  # the store persists across tests by design
    client = await hass_ws_client(hass)

    out = await _send(client, 1, {"type": "phil9000/analysis_log"})
    assert out["success"] is True and out["result"]["entries"] == []
    assert out["result"]["running"] is False  # panel's on-open run status

    await client.send_json({"id": 2, "type": "phil9000/subscribe_analysis_log"})
    assert (await client.receive_json())["success"] is True

    _log_run(runtime, "info", "Run started (manual)")
    push = await client.receive_json()
    assert push["id"] == 2 and push["type"] == "event"
    assert push["event"]["message"] == "Run started (manual)"
    assert push["event"]["level"] == "info"

    _log_run(runtime, "error", "Run failed: boom")
    push = await client.receive_json()
    assert push["event"]["level"] == "error"

    # Fetch returns the buffer newest-first.
    out = await _send(client, 3, {"type": "phil9000/analysis_log"})
    assert [e["message"] for e in out["result"]["entries"]] == [
        "Run failed: boom",
        "Run started (manual)",
    ]


async def test_set_name_persists_and_flags_custom_name(hass: HomeAssistant, hass_ws_client) -> None:
    seed_behaviours(hass, end_of_work_day(status=BehaviourStatus.CANDIDATE))
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    out = await _send(
        client,
        1,
        {
            "type": "phil9000/set_name",
            "behaviour_id": "end_of_work_day",
            "name": "Dad clocks off",
        },
    )
    assert out["success"] is True
    reloaded = reload_behaviours(hass)[0]
    assert reloaded.name == "Dad clocks off"
    assert reloaded.custom_name is True

    out = await _send(client, 2, {"type": "phil9000/set_name", "behaviour_id": "nope", "name": "X"})
    assert out["success"] is False
    assert out["error"]["code"] == "not_found"


# -- monitoring and mutes ------------------------------------------------------


async def test_monitoring_reports_specs_and_mutes(hass: HomeAssistant, hass_ws_client) -> None:
    await setup_entry(
        hass,
        data={
            CONF_ENTITIES: ["binary_sensor", "light.desk"],
            CONF_EXCLUDE_ENTITIES: [KITCHEN],
        },
    )
    client = await hass_ws_client(hass)

    out = await _send(client, 1, {"type": "phil9000/monitoring"})
    assert out["success"] is True
    result = out["result"]
    assert result["domains"] == ["binary_sensor"]
    assert result["entities"] == ["light.desk"]
    assert result["muted"] == [KITCHEN]
    assert isinstance(result["observed"], list)


async def test_mute_entity_persists_and_stops_live_rows(
    hass: HomeAssistant, hass_ws_client
) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    client = await hass_ws_client(hass)

    await client.send_json({"id": 7, "type": "phil9000/subscribe_activity"})
    assert (await client.receive_json())["success"] is True

    out = await _send(client, 8, {"type": "phil9000/mute_entity", "entity_id": OFFICE})
    assert out["success"] is True, out
    assert out["result"] == {"muted": [OFFICE]}
    # Persisted on the entry, applied in place — same runtime, no reload.
    assert entry.data[CONF_EXCLUDE_ENTITIES] == [OFFICE]
    assert hass.data[DOMAIN][entry.entry_id] is runtime

    # The live subscription keeps working; only the office rows are gone.
    await fire_evening(hass, day=25)
    push = await client.receive_json()
    assert push["id"] == 7 and push["type"] == "event"
    assert push["event"]["entity_id"] == KITCHEN
    assert reload_behaviours(hass)[0].occurrences == 0  # half a sequence: no match

    # Muting twice is a no-op with the same answer.
    out = await _send(client, 9, {"type": "phil9000/mute_entity", "entity_id": OFFICE})
    assert out["success"] is True
    assert out["result"] == {"muted": [OFFICE]}
    assert entry.data[CONF_EXCLUDE_ENTITIES] == [OFFICE]


async def test_unmute_entity_restores_live_rows(hass: HomeAssistant, hass_ws_client) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(
        hass, data={CONF_ENTITIES: [OFFICE, KITCHEN], CONF_EXCLUDE_ENTITIES: [OFFICE]}
    )
    client = await hass_ws_client(hass)

    await client.send_json({"id": 7, "type": "phil9000/subscribe_activity"})
    assert (await client.receive_json())["success"] is True

    await fire_evening(hass, day=25)  # office muted: kitchen only
    assert (await client.receive_json())["event"]["entity_id"] == KITCHEN

    out = await _send(client, 8, {"type": "phil9000/unmute_entity", "entity_id": OFFICE})
    assert out["success"] is True
    assert out["result"] == {"muted": []}
    assert CONF_EXCLUDE_ENTITIES not in entry.data or not entry.data[CONF_EXCLUDE_ENTITIES]

    await fire_evening(hass, day=26)  # both steps now observed: both rows
    assert (await client.receive_json())["event"]["entity_id"] == OFFICE
    assert (await client.receive_json())["event"]["entity_id"] == KITCHEN
    await flush_saves(hass)  # occurrence bumps persist on a debounce
    assert reload_behaviours(hass)[0].occurrences == 1


async def test_mute_rejects_invalid_entity_id(hass: HomeAssistant, hass_ws_client) -> None:
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    out = await _send(client, 1, {"type": "phil9000/mute_entity", "entity_id": "not an id"})
    assert out["success"] is False
    assert out["error"]["code"] == "invalid_format"


# -- set_observed (the panel's entity browser) ---------------------------------


async def test_set_observed_untick_drops_spec_and_mutes(
    hass: HomeAssistant, hass_ws_client
) -> None:
    entry = await setup_entry(hass)  # explicit specs: [OFFICE, KITCHEN]
    runtime = hass.data[DOMAIN][entry.entry_id]
    client = await hass_ws_client(hass)

    out = await _send(
        client, 1, {"type": "phil9000/set_observed", "entity_id": OFFICE, "observed": False}
    )
    assert out["success"] is True, out
    assert entry.data[CONF_ENTITIES] == [KITCHEN]
    assert entry.data[CONF_EXCLUDE_ENTITIES] == [OFFICE]
    assert not runtime.subscriptions.matches(OFFICE)
    assert runtime.subscriptions.matches(KITCHEN)


async def test_set_observed_tick_covers_unsubscribed_entity(
    hass: HomeAssistant, hass_ws_client
) -> None:
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    client = await hass_ws_client(hass)
    hass.states.async_set("sensor.hallway_temp", "19")

    out = await _send(
        client,
        1,
        {"type": "phil9000/set_observed", "entity_id": "sensor.hallway_temp", "observed": True},
    )
    assert out["success"] is True, out
    assert "sensor.hallway_temp" in entry.data[CONF_ENTITIES]
    assert runtime.subscriptions.matches("sensor.hallway_temp")

    # Re-ticking an already-covered entity changes nothing (still no domain
    # spec here: the default entry uses exact ids).
    out = await _send(
        client, 2, {"type": "phil9000/set_observed", "entity_id": KITCHEN, "observed": True}
    )
    assert out["result"]["explicit"] == sorted([KITCHEN, OFFICE, "sensor.hallway_temp"])


async def test_set_observed_untick_mutes_domain_covered_entity(
    hass: HomeAssistant, hass_ws_client
) -> None:
    entry = await setup_entry(hass, data={CONF_ENTITIES: ["binary_sensor"]})
    runtime = hass.data[DOMAIN][entry.entry_id]
    client = await hass_ws_client(hass)

    out = await _send(
        client, 1, {"type": "phil9000/set_observed", "entity_id": OFFICE, "observed": False}
    )
    assert out["success"] is True, out
    # Removing the domain spec would nuke every sensor: muting is the way.
    assert entry.data[CONF_ENTITIES] == ["binary_sensor"]
    assert entry.data[CONF_EXCLUDE_ENTITIES] == [OFFICE]
    assert not runtime.subscriptions.matches(OFFICE)

    # Re-tick unmutes without leaving a redundant explicit spec behind.
    out = await _send(
        client, 2, {"type": "phil9000/set_observed", "entity_id": OFFICE, "observed": True}
    )
    assert out["result"]["muted"] == []
    assert entry.data[CONF_ENTITIES] == ["binary_sensor"]
    assert CONF_EXCLUDE_ENTITIES not in entry.data


async def test_set_observed_untick_of_unobserved_entity_is_noop(
    hass: HomeAssistant, hass_ws_client
) -> None:
    entry = await setup_entry(hass)
    client = await hass_ws_client(hass)

    out = await _send(
        client, 1, {"type": "phil9000/set_observed", "entity_id": "sensor.other", "observed": False}
    )
    assert out["success"] is True, out
    assert out["result"]["muted"] == []  # no phantom mute recorded
    assert CONF_EXCLUDE_ENTITIES not in entry.data


# -- domain checklist -----------------------------------------------------------


async def test_monitoring_lists_domain_options_with_labels(
    hass: HomeAssistant, hass_ws_client
) -> None:
    await setup_entry(hass, data={CONF_ENTITIES: ["binary_sensor", "light.desk"]})
    client = await hass_ws_client(hass)

    out = await _send(client, 1, {"type": "phil9000/monitoring"})
    options = {d["value"]: d for d in out["result"]["domain_options"]}
    assert "binary_sensor" in options and "switch" in options
    # Compact label for the checklist; the examples moved to a hover hint.
    assert options["binary_sensor"]["label"] == "Binary sensors"
    assert options["binary_sensor"]["hint"] == "motion, doors, presence"
    assert options["switch"]["hint"] == ""
    assert out["result"]["domains"] == ["binary_sensor"]


async def test_set_domains_swaps_checklist_and_keeps_panel_specs(
    hass: HomeAssistant, hass_ws_client
) -> None:
    entry = await setup_entry(
        hass,
        data={
            CONF_ENTITIES: ["binary_sensor", "light.desk"],
            CONF_EXCLUDE_ENTITIES: [KITCHEN],
        },
    )
    runtime = hass.data[DOMAIN][entry.entry_id]
    client = await hass_ws_client(hass)

    out = await _send(client, 1, {"type": "phil9000/set_domains", "domains": ["switch"]})
    assert out["success"] is True, out
    assert entry.data[CONF_ENTITIES] == sorted(["switch", "light.desk"])
    assert entry.data[CONF_EXCLUDE_ENTITIES] == [KITCHEN]  # mutes untouched
    assert not runtime.subscriptions.matches(OFFICE)  # domain unchecked live
    assert runtime.subscriptions.matches("light.desk")

    out = await _send(client, 2, {"type": "phil9000/set_domains", "domains": ["binary_sensor"]})
    assert runtime.subscriptions.matches(OFFICE)

    out = await _send(client, 3, {"type": "phil9000/set_domains", "domains": ["bogus_domain"]})
    assert out["success"] is False
    assert out["error"]["code"] == "invalid_format"


# -- admin gating ----------------------------------------------------------------


async def test_mutating_commands_require_admin(
    hass: HomeAssistant, hass_ws_client, hass_read_only_access_token
) -> None:
    """Reads stay open; anything that amends needs an admin user."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    client = await hass_ws_client(hass, access_token=hass_read_only_access_token)

    # Reads work for everyone.
    out = await _send(client, 1, {"type": "phil9000/behaviours"})
    assert out["success"] is True
    assert out["result"]["behaviours"][0]["status"] == "confirmed"
    out = await _send(client, 2, {"type": "phil9000/monitoring"})
    assert out["success"] is True

    mutations: list[dict] = [
        {"type": "phil9000/set_status", "behaviour_id": "end_of_work_day", "status": "dismissed"},
        {"type": "phil9000/set_name", "behaviour_id": "end_of_work_day", "name": "Nope"},
        {"type": "phil9000/set_actions", "behaviour_id": "end_of_work_day", "actions": []},
        {"type": "phil9000/mute_entity", "entity_id": OFFICE},
        {"type": "phil9000/unmute_entity", "entity_id": OFFICE},
        {"type": "phil9000/set_observed", "entity_id": OFFICE, "observed": False},
        {"type": "phil9000/set_domains", "domains": ["switch"]},
        {"type": "phil9000/run_analysis"},
        {"type": "phil9000/record_mode", "mode": "trigger"},
        {"type": "phil9000/record_remove", "kind": "trigger", "item_id": "abc"},
        {"type": "phil9000/record_notes", "notes": "hi"},
        {"type": "phil9000/record_clear"},
        {"type": "phil9000/record_propose"},
        {"type": "phil9000/record_refine", "message": "hi"},
        {"type": "phil9000/record_save"},
        {"type": "phil9000/delete_behaviour", "behaviour_id": "end_of_work_day"},
        {"type": "phil9000/refine_behaviour", "behaviour_id": "end_of_work_day", "message": "hi"},
    ]
    for i, payload in enumerate(mutations, start=3):
        out = await _send(client, i, payload)
        assert out["success"] is False, payload
        assert out["error"]["code"] == "unauthorized", payload

    # The recording surface stays readable for everyone.
    out = await _send(client, len(mutations) + 3, {"type": "phil9000/record_status"})
    assert out["success"] is True

    # And nothing actually changed.
    runtime = hass.data[DOMAIN][entry.entry_id]
    assert runtime.engine.behaviours["end_of_work_day"].status is BehaviourStatus.CONFIRMED
    assert entry.data == {CONF_ENTITIES: [OFFICE, KITCHEN]}
    assert not entry.data.get(CONF_EXCLUDE_ENTITIES)


# -- recording (teach a rule by demonstration) --------------------------------


async def test_record_flow_capture_prune_notes_and_persist(
    hass: HomeAssistant, hass_ws_client
) -> None:
    from custom_components.phil9000.yaml_store import RecordingStore

    await setup_entry(hass)
    client = await hass_ws_client(hass)

    # The phpc config dir is shared between tests; start from an empty
    # session. (Command ids must strictly increase per connection.)
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    out = await _send(client, 2, {"type": "phil9000/record_status"})
    assert out["success"] is True
    assert out["result"]["mode"] is None and out["result"]["triggers"] == []

    out = await _send(client, 3, {"type": "phil9000/record_mode", "mode": "trigger"})
    assert out["result"]["mode"] == "trigger" and out["result"]["started_at"]

    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()

    out = await _send(client, 4, {"type": "phil9000/record_mode", "mode": "action"})
    assert [i["entity_id"] for i in out["result"]["triggers"]] == [OFFICE]

    # switch.desk is not an observed entity — actions capture it anyway.
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    # But action capture respects what a demonstration can be: sensing-only
    # domains never fill the list, observed or not (live-report bug: an action
    # recording "filled with sensor data").
    _fire_state_changed(
        hass, "sensor.workbench_power", "low", "high", datetime(2026, 11, 25, 18, 2, 30, tzinfo=UTC)
    )
    _fire_state_changed(hass, OFFICE, "on", "off", datetime(2026, 11, 25, 18, 2, 40, tzinfo=UTC))
    await hass.async_block_till_done()
    out = await _send(client, 5, {"type": "phil9000/record_status"})
    assert [i["entity_id"] for i in out["result"]["actions"]] == ["switch.desk"]

    # Prune an irrelevant capture, then drop the session back to one item.
    item_id = out["result"]["triggers"][0]["item_id"]
    out = await _send(
        client, 6, {"type": "phil9000/record_remove", "kind": "trigger", "item_id": item_id}
    )
    assert out["result"]["triggers"] == []
    out = await _send(
        client, 7, {"type": "phil9000/record_remove", "kind": "trigger", "item_id": "nope"}
    )
    assert out["success"] is False and out["error"]["code"] == "not_found"

    out = await _send(client, 8, {"type": "phil9000/record_notes", "notes": " weekdays only "})
    assert out["result"]["notes"] == "weekdays only"
    # Every recording response carries the flow flag — the panel swaps its
    # whole snapshot with the response, so a missing flag flipped its card
    # to the simplified variant and hid the notes box (delete-a-capture bug).
    assert out["result"]["llm_available"] is False

    # The session lives on disk, so an HA restart mid-recording loses nothing.
    session = RecordingStore(hass.config.path("phil9000", "recording.yaml")).load()
    assert session.mode == "action"
    assert session.notes == "weekdays only"
    assert [i.entity_id for i in session.actions] == ["switch.desk"]

    out = await _send(client, 9, {"type": "phil9000/record_clear"})
    assert out["result"]["triggers"] == [] and out["result"]["mode"] is None


async def test_record_clear_kind_empties_only_its_bucket(
    hass: HomeAssistant, hass_ws_client
) -> None:
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    await _send(client, 2, {"type": "phil9000/record_mode", "mode": "trigger"})
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    _fire_state_changed(hass, KITCHEN, "off", "on", datetime(2026, 11, 25, 18, 1, tzinfo=UTC))
    await hass.async_block_till_done()
    await _send(client, 3, {"type": "phil9000/record_mode", "mode": "action"})
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    await hass.async_block_till_done()

    out = await _send(client, 4, {"type": "phil9000/record_clear", "kind": "trigger"})
    assert out["success"] is True
    assert out["result"]["triggers"] == []
    assert [i["entity_id"] for i in out["result"]["actions"]] == ["switch.desk"]
    assert out["result"]["mode"] == "action"  # the session keeps running

    out = await _send(client, 5, {"type": "phil9000/record_clear", "kind": "everything"})
    assert out["success"] is False  # schema rejects anything but a bucket


async def test_subscribe_recording_pushes_snapshots(hass: HomeAssistant, hass_ws_client) -> None:
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    assert (await _send(client, 6, {"type": "phil9000/record_clear"}))["success"] is True
    await client.send_json({"id": 7, "type": "phil9000/subscribe_recording"})
    out = await client.receive_json()
    assert out["success"] is True

    # The handler pushes before replying: event first, then the command result.
    await client.send_json({"id": 8, "type": "phil9000/record_mode", "mode": "trigger"})
    push = await client.receive_json()
    assert push["id"] == 7 and push["event"]["mode"] == "trigger"
    out = await client.receive_json()
    assert out["id"] == 8 and out["success"] is True

    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    push = await client.receive_json()
    assert push["id"] == 7
    assert [i["entity_id"] for i in push["event"]["triggers"]] == [OFFICE]
    # Every snapshot tells the panel which flow to offer (this test
    # household has no agent configured: the simplified no-LLM card).
    assert push["event"]["llm_available"] is False


RECORD_REPLY = json.dumps(
    {
        "name": "Desk work start",
        "description": "Phil's desk wakes up when work starts.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "on"},
            {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 420},
        ],
        "weekdays": [1, 2, 3, 4, 5],
        "time_start": "08:00",
        "time_end": "11:00",
        "cooldown_seconds": 3600,
        "actions": [
            {"domain": "switch", "service": "turn_on", "entity_id": "switch.desk", "data": {}}
        ],
        "reply": "Desk power on when work starts, weekday mornings.",
    }
)


class _FakeRecordAgent:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[str] = []

    async def __call__(self, hass, agent_id, prompt):  # noqa: ANN001
        self.calls.append(prompt)
        return self.reply


async def _record_morning_demo(hass: HomeAssistant, client: object, base: int) -> None:
    """Arm, capture office+kitchen triggers and the desk action, disarm."""
    await _send(client, base + 1, {"type": "phil9000/record_mode", "mode": "trigger"})
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 8, 50, tzinfo=UTC))
    _fire_state_changed(hass, KITCHEN, "off", "on", datetime(2026, 11, 25, 8, 52, tzinfo=UTC))
    await hass.async_block_till_done()
    await _send(client, base + 2, {"type": "phil9000/record_mode", "mode": "action"})
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 8, 53, tzinfo=UTC))
    await hass.async_block_till_done()


async def test_record_propose_refine_and_create(
    hass: HomeAssistant, hass_ws_client, monkeypatch
) -> None:
    calls = capture_calls(hass, "switch", "turn_on")
    seed_behaviours(hass)  # shared config dir: start with no behaviours at all
    await setup_entry(hass)
    agent = _FakeRecordAgent(RECORD_REPLY)
    monkeypatch.setattr(analysis, "async_call_agent", agent)
    client = await hass_ws_client(hass)
    assert (await _send(client, 3, {"type": "phil9000/record_clear"}))["success"] is True

    # An empty session fails friendly, without spending an agent call.
    out = await _send(client, 4, {"type": "phil9000/record_propose"})
    assert out["success"] is False and out["error"]["code"] == "not_supported"
    assert agent.calls == []

    await _record_morning_demo(hass, client, base=5)

    out = await _send(client, 10, {"type": "phil9000/record_propose"})
    assert out["success"] is True, out
    proposal = out["result"]["proposal"]
    assert proposal["name"] == "Desk work start"
    assert proposal["weekdays"] == [1, 2, 3, 4, 5]
    # The prompt really showed the model the demonstration.
    assert "switch.desk off -> on" in agent.calls[0]
    assert "(+120s)" in agent.calls[0]

    # Refine: the model replies with the weekday constraint removed.
    agent.reply = json.dumps({**json.loads(RECORD_REPLY), "weekdays": [], "reply": "Any day now."})
    out = await _send(client, 11, {"type": "phil9000/record_refine", "message": "any day please"})
    assert out["success"] is True, out
    assert out["result"]["proposal"]["weekdays"] == []
    assert "any day please" in agent.calls[1]
    assert "Desk work start" in agent.calls[1]  # the current proposal was included

    out = await _send(client, 12, {"type": "phil9000/record_save"})
    assert out["success"] is True, out
    behaviour_id = out["result"]["behaviour_id"]
    assert behaviour_id.startswith("rec-")

    created = {b.id: b for b in reload_behaviours(hass)}[behaviour_id]
    assert created.status is BehaviourStatus.CONFIRMED
    assert created.confidence == 1.0
    assert created.actions[0].entity_id == "switch.desk"

    # The session was discarded…
    out = await _send(client, 13, {"type": "phil9000/record_status"})
    assert out["result"]["triggers"] == [] and out["result"]["proposal"] is None

    # …and the taught rule is live: replay the morning, the desk is switched.
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 26, 8, 50, tzinfo=UTC))
    _fire_state_changed(hass, KITCHEN, "off", "on", datetime(2026, 11, 26, 8, 52, tzinfo=UTC))
    await hass.async_block_till_done()
    assert len(calls) == 1


async def test_refine_behaviour_command(hass: HomeAssistant, hass_ws_client, monkeypatch) -> None:
    """Refining a created recorded automation STAGES a revision: the live
    automation is untouched until Create automation applies it in place."""
    seed_behaviours(hass, end_of_work_day())  # a non-rec- behaviour for the refusal case
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    from custom_components.phil9000.recording import proposal_to_behaviour

    behaviour = proposal_to_behaviour(json.loads(RECORD_REPLY), behaviour_id="rec-abc123")
    behaviour.occurrences = 7
    runtime.engine.add_behaviour(behaviour)

    agent = _FakeRecordAgent(
        json.dumps({**json.loads(RECORD_REPLY), "weekdays": [], "reply": "Any day now."})
    )
    monkeypatch.setattr(analysis, "async_call_agent", agent)
    client = await hass_ws_client(hass)

    out = await _send(
        client,
        3,
        {
            "type": "phil9000/refine_behaviour",
            "behaviour_id": "rec-abc123",
            "message": "any day please",
        },
    )
    assert out["success"] is True, out
    assert out["result"]["reply"] == "Any day now."
    # The prompt showed the existing definition, and the request.
    assert "Desk work start" in agent.calls[0]
    assert "any day please" in agent.calls[0]
    # Parked, not applied: the automation runs unchanged (history intact).
    live = runtime.engine.behaviours["rec-abc123"]
    assert live.weekdays == {1, 2, 3, 4, 5} and live.occurrences == 7
    assert runtime.recording.proposal_id == "rec-abc123"
    assert runtime.recording.proposal is not None
    # The recording card announces the parked revision.
    out = await _send(client, 4, {"type": "phil9000/record_status"})
    assert out["result"]["proposal_revises"] == "Desk work start"

    # A further refine works straight from the card (no demonstration left):
    # it edits the parked revision, still without touching the automation.
    agent.reply = json.dumps(
        {
            **json.loads(RECORD_REPLY),
            "name": "Desk work anytime",
            "weekdays": [],
            "cooldown_seconds": 600,
            "reply": "Any day, shorter cooldown.",
        }
    )
    out = await _send(client, 5, {"type": "phil9000/record_refine", "message": "shorter cooldown"})
    assert out["success"] is True, out
    assert out["result"]["proposal"]["name"] == "Desk work anytime"
    assert live.name == "Desk work start"  # still untouched
    # The terminal log entry carries running=False: the panel's banner must
    # clear right after the revision is staged.
    assert runtime.analysis_log[-1]["running"] is False

    # Create applies the staged revision in place: identity, history and
    # status survive, the revised definition lands.
    out = await _send(client, 6, {"type": "phil9000/record_save"})
    assert out["success"] is True and out["result"]["behaviour_id"] == "rec-abc123"
    applied = {b.id: b for b in reload_behaviours(hass)}["rec-abc123"]
    assert applied.name == "Desk work anytime"  # custom_name was never set
    assert applied.weekdays == set()
    assert applied.cooldown_seconds == 600
    assert applied.actions[0].entity_id == "switch.desk"
    assert applied.status is BehaviourStatus.CONFIRMED
    assert applied.occurrences == 7  # detection history preserved by the apply
    assert runtime.recording.proposal is None and runtime.recording.proposal_id is None

    # Discarding a parked revision must NOT delete the live automation.
    agent.reply = json.dumps({**json.loads(RECORD_REPLY), "weekdays": [6], "reply": "Saturdays."})
    out = await _send(
        client,
        7,
        {
            "type": "phil9000/refine_behaviour",
            "behaviour_id": "rec-abc123",
            "message": "saturday",
        },
    )
    assert out["success"] is True, out
    out = await _send(client, 8, {"type": "phil9000/record_clear"})
    assert out["success"] is True
    assert runtime.recording.proposal is None
    assert "rec-abc123" in runtime.engine.behaviours  # not removed by the discard
    assert runtime.engine.behaviours["rec-abc123"].weekdays == set()  # definition unchanged

    # Unknown and non-recorded ids refuse with the evidence.
    out = await _send(
        client,
        9,
        {"type": "phil9000/refine_behaviour", "behaviour_id": "rec-missing", "message": "x"},
    )
    assert out["success"] is False and "no behaviour" in out["error"]["message"]
    out = await _send(
        client,
        10,
        {"type": "phil9000/refine_behaviour", "behaviour_id": "end_of_work_day", "message": "x"},
    )
    assert out["success"] is False and "only recorded automations" in out["error"]["message"]


async def test_delete_behaviour_command(hass: HomeAssistant, hass_ws_client) -> None:
    """A real delete: engine + store, gone — no Dismiss/Reopen gymnastics."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    client = await hass_ws_client(hass)

    out = await _send(
        client, 2, {"type": "phil9000/delete_behaviour", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is True, out
    await hass.async_block_till_done()
    assert runtime.engine.behaviours == {}
    assert list(reload_behaviours(hass)) == []

    # Deleting twice fails with the evidence, without touching anything.
    out = await _send(
        client, 3, {"type": "phil9000/delete_behaviour", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is False and "no behaviour" in out["error"]["message"]


async def test_record_save_direct_maps_on_off_actions(hass: HomeAssistant, hass_ws_client) -> None:
    calls = capture_calls(hass, "switch", "turn_on")
    seed_behaviours(hass)  # shared config dir: start with no behaviours at all
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    assert (await _send(client, 3, {"type": "phil9000/record_clear"}))["success"] is True

    await _record_morning_demo(hass, client, base=5)

    # Without a proposal, plain save refuses and points at the options.
    out = await _send(client, 20, {"type": "phil9000/record_save"})
    assert out["success"] is False and out["error"]["code"] == "not_supported"

    out = await _send(client, 21, {"type": "phil9000/record_save", "direct": True})
    assert out["success"] is True, out
    created = {b.id: b for b in reload_behaviours(hass)}[out["result"]["behaviour_id"]]
    assert created.status is BehaviourStatus.CONFIRMED
    assert [s.entity_id for s in created.steps] == [OFFICE, KITCHEN]
    assert created.actions[0].service == "turn_on"

    # No time windows or weekday constraints in direct mode: fire any evening.
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 26, 18, 0, tzinfo=UTC))
    _fire_state_changed(hass, KITCHEN, "off", "on", datetime(2026, 11, 26, 18, 1, tzinfo=UTC))
    await hass.async_block_till_done()
    assert len(calls) == 1


# -- the event ring in the activity feed ---------------------------------------


async def test_activity_merges_the_event_ring(
    hass: HomeAssistant, hass_ws_client, monkeypatch
) -> None:
    """Presses join the feed even though the recorder never holds them."""
    await setup_entry(hass, data={CONF_ENTITIES: ["event.bedside_button"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    runtime.event_rows.extend(
        [
            {
                "entity_id": "event.bedside_button",
                "at": "2026-11-22T21:00:00+00:00",
                "old_state": None,
                "new_state": "toggle",
                "event": True,
            },
            {
                "entity_id": "event.bedside_button",
                "at": "2026-11-22T21:00:30+00:00",
                "old_state": None,
                "new_state": "toggle",
                "event": True,
            },
        ]
    )

    async def no_recorder(hass_arg, entity_ids, limit):  # noqa: ANN001
        raise analysis.AnalysisUnavailableError("the recorder is not available")

    monkeypatch.setattr(analysis, "async_fetch_activity", no_recorder)
    client = await hass_ws_client(hass)
    out = await _send(client, 1, {"type": "phil9000/activity"})
    assert out["success"] is True
    presses = out["result"]["items"]
    assert [r["new_state"] for r in presses] == ["toggle", "toggle"]  # both presses, newest first
    assert "PHIL9000's own log" in out["result"]["hint"]


async def test_activity_feed_hides_muted_and_stale_presses(
    hass: HomeAssistant, hass_ws_client, monkeypatch
) -> None:
    await setup_entry(hass, data={CONF_ENTITIES: ["event.bedside_button"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    now = datetime.now(UTC)
    runtime.event_rows.extend(
        [
            {
                "entity_id": "event.bedside_button",
                "at": now.isoformat(),
                "old_state": None,
                "new_state": "toggle",
                "event": True,
            },
            {  # muted after the press was captured
                "entity_id": "event.other_button",
                "at": now.isoformat(),
                "old_state": None,
                "new_state": "single",
                "event": True,
            },
            {  # older than the feed window
                "entity_id": "event.bedside_button",
                "at": (now - timedelta(days=30)).isoformat(),
                "old_state": None,
                "new_state": "double",
                "event": True,
            },
        ]
    )
    runtime.subscriptions.excluded.add("event.other_button")

    async def no_rows(hass_arg, entity_ids, limit):  # noqa: ANN001
        return []

    monkeypatch.setattr(analysis, "async_fetch_activity", no_rows)
    client = await hass_ws_client(hass)
    out = await _send(client, 1, {"type": "phil9000/activity"})
    items = out["result"]["items"]
    assert [(r["entity_id"], r["new_state"]) for r in items] == [("event.bedside_button", "toggle")]


async def _recording_with_proposal(hass: HomeAssistant, client, start_id: int) -> str:
    """Capture a real trigger + action, propose, return the candidate id."""
    await _send(client, start_id, {"type": "phil9000/record_mode", "mode": "trigger"})
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    await _send(client, start_id + 1, {"type": "phil9000/record_mode", "mode": "action"})
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    await hass.async_block_till_done()
    out = await _send(client, start_id + 2, {"type": "phil9000/record_propose"})
    assert out["success"] is True, out
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    return runtime.recording.proposal_id


async def test_record_save_confirms_the_listed_candidate(
    hass: HomeAssistant, hass_ws_client, monkeypatch
) -> None:
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    async def fake_agent(hass_, agent_id, prompt):  # noqa: ANN001, ARG001
        return json.dumps(
            {
                "name": "Evening handoff",
                "steps": [{"entity_id": OFFICE, "to_state": "on"}],
                "actions": [{"domain": "switch", "service": "turn_on", "entity_id": "switch.desk"}],
                "reply": "ok",
            }
        )

    monkeypatch.setattr(analysis, "async_call_agent", fake_agent)
    # The shared phpc config dir may carry rec- rows recorded by other tests.
    for bid in [b for b in runtime.engine.behaviours if b.startswith("rec-")]:
        runtime.engine.remove_behaviour(bid)
    proposal_id = await _recording_with_proposal(hass, client, start_id=2)

    out = await _send(client, 5, {"type": "phil9000/record_save"})
    assert out["success"] is True
    behaviour = runtime.engine.behaviours[proposal_id]  # same id: no duplicate rows
    assert behaviour.status is BehaviourStatus.CONFIRMED
    assert [bid for bid in runtime.engine.behaviours if bid.startswith("rec-")] == [proposal_id]
    assert runtime.recording.mode is None and runtime.recording.proposal is None


async def test_record_discard_removes_the_pending_candidate(
    hass: HomeAssistant, hass_ws_client, monkeypatch
) -> None:
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    async def fake_agent(hass_, agent_id, prompt):  # noqa: ANN001, ARG001
        return json.dumps(
            {
                "name": "Evening handoff",
                "steps": [{"entity_id": OFFICE, "to_state": "on"}],
                "actions": [],
                "reply": "ok",
            }
        )

    monkeypatch.setattr(analysis, "async_call_agent", fake_agent)
    for bid in [b for b in runtime.engine.behaviours if b.startswith("rec-")]:
        runtime.engine.remove_behaviour(bid)
    proposal_id = await _recording_with_proposal(hass, client, start_id=2)
    assert proposal_id in runtime.engine.behaviours

    out = await _send(client, 5, {"type": "phil9000/record_clear"})
    assert out["success"] is True
    assert proposal_id not in runtime.engine.behaviours  # the proposal left the list too
    assert runtime.recording.proposal_id is None and runtime.recording.mode is None


# -- no-LLM households: the simplified record flow ----------------------------


async def test_record_status_flags_llm_routes(hass: HomeAssistant, hass_ws_client) -> None:
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    # No configured agent and no agent integration: simplified card.
    out = await _send(client, 1, {"type": "phil9000/record_status"})
    assert out["result"]["llm_available"] is False

    # Any installed agent integration counts (it backs the default agent)…
    hass.states.async_set("ai_task.some_model", "unknown")
    out = await _send(client, 2, {"type": "phil9000/record_status"})
    assert out["result"]["llm_available"] is True

    # …and the flag is re-evaluated live when the integration disappears.
    hass.states.async_remove("ai_task.some_model")
    await hass.async_block_till_done()
    out = await _send(client, 3, {"type": "phil9000/record_status"})
    assert out["result"]["llm_available"] is False


async def test_record_status_flags_a_configured_agent(hass: HomeAssistant, hass_ws_client) -> None:
    await setup_entry(hass, options={OPTION_AGENT_ID: "conversation.test"})
    client = await hass_ws_client(hass)
    out = await _send(client, 1, {"type": "phil9000/record_status"})
    assert out["result"]["llm_available"] is True


async def test_record_direct_save_builds_without_llm(hass: HomeAssistant, hass_ws_client) -> None:
    """Agent-less households: Create automation converts exactly as shown."""
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    await _send(client, 2, {"type": "phil9000/record_mode", "mode": "trigger"})
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    await _send(client, 3, {"type": "phil9000/record_mode", "mode": "action"})
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    await hass.async_block_till_done()

    out = await _send(client, 4, {"type": "phil9000/record_save", "direct": True})
    assert out["success"] is True
    rec_ids = [bid for bid in runtime.engine.behaviours if bid.startswith("rec-")]
    assert len(rec_ids) == 1
    behaviour = runtime.engine.behaviours[rec_ids[0]]
    assert behaviour.status is BehaviourStatus.CONFIRMED
    assert behaviour.steps[0].entity_id == OFFICE
    assert behaviour.actions[0].service == "turn_on"
    assert runtime.recording.mode is None and runtime.recording.proposal_id is None


async def test_record_card_respects_the_ai_master_switch(
    hass: HomeAssistant, hass_ws_client
) -> None:
    """ai_enabled off beats a configured agent: the card simplifies itself."""
    await setup_entry(
        hass, options={OPTION_AGENT_ID: "conversation.test", OPTION_AI_ENABLED: False}
    )
    client = await hass_ws_client(hass)
    out = await _send(client, 1, {"type": "phil9000/record_status"})
    assert out["result"]["llm_available"] is False
