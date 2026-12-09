"""Websocket API tests (Milestone 4): the frontend's data surface."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant

from custom_components.phil9000 import agent as agent_module
from custom_components.phil9000 import analysis
from custom_components.phil9000.const import (
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    DOMAIN,
    OPTION_AGENT_ID,
    OPTION_AI_ENABLED,
)
from custom_components.phil9000.models import BehaviourStatus
from tests.helpers import (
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

pytest.importorskip("pytest_homeassistant_custom_component")


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


async def _send(client, msg_id: int, payload: dict) -> dict:
    await client.send_json({"id": msg_id, **payload})
    return await client.receive_json()


async def test_recording_commands_serialize_behind_the_command_lock(
    hass: HomeAssistant, hass_ws_client, tmp_path
) -> None:
    """Review #4 F2 regression: recording commands interleaved freely — a
    second connection could flip mode or stage a proposal into the session
    Create was mid-way through (read → validate → commit → clear), losing
    work. Every command handler now queues behind the runtime's recording
    command lock. (Config dir isolated: record_mode persists the session.)"""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    client = await hass_ws_client(hass)

    guard = runtime._recording_cmd_lock  # stand in for a long-running Create
    await guard.acquire()
    try:
        task = asyncio.create_task(
            _send(client, 11, {"type": "phil9000/record_mode", "mode": "trigger"})
        )
        await asyncio.sleep(0.1)
        assert not task.done()  # the command waits behind the held lock
    finally:
        guard.release()
    result = await asyncio.wait_for(task, 1)
    assert result["success"] is True
    assert runtime.recording.mode == "trigger"


async def test_behaviours_list_preview_and_learned_create(
    hass: HomeAssistant, hass_ws_client, tmp_path
) -> None:
    """The unified card data: the stored draft previews the Create, then
    Create → native.

    Confirming a candidate through the websocket no longer flips a status:
    the stored draft is created in Home Assistant, the engine row
    disappears, and the native list gains a ``learned`` row with the
    pattern's sighting count as provenance.
    """
    from homeassistant.setup import async_setup_component

    from custom_components.phil9000 import learned

    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    # Drop the schedule so the replay is clock-proof.
    behaviour.weekdays = set()
    behaviour.time_start = behaviour.time_end = None
    # The nightly's draft (D12): what the card previews is what Create builds.
    behaviour.draft = learned.build_behaviour_draft(
        behaviour,
        allowed_entities={OFFICE, KITCHEN},
        service_exists=lambda domain, service: True,
    )

    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    # The seed has no actions: Create falls back to announcing the detection.
    capture_calls(hass, "persistent_notification", "create")
    seed_behaviours(hass, behaviour)
    # The sensor entities exist, so the (exact-id) subscription expands to them.
    hass.states.async_set(OFFICE, "on")
    hass.states.async_set(KITCHEN, "off")
    await setup_entry(hass)

    client = await hass_ws_client(hass)

    # List: the candidate is visible with its steps and a Create preview —
    # the draft's summary lines plus the exact YAML.
    out = await _send(client, 1, {"type": "phil9000/behaviours"})
    assert out["success"] is True
    assert out["result"]["observed_entities"] == sorted(
        [OFFICE, KITCHEN]
    )  # exact-id subscription expanded
    listed = out["result"]["behaviours"][0]
    assert listed["id"] == "end_of_work_day"
    assert listed["status"] == "candidate"
    assert len(listed["steps"]) == 2
    assert "last_detection" not in listed  # the engine's evidence is gone (Phase 4)
    assert listed["preview"] and "preview_error" not in listed
    assert any("kitchen_presence" in line for line in listed["preview"])
    assert any("announces" in line for line in listed["preview_notes"])
    assert "triggers:" in listed["preview_yaml"]

    # Create automation: HA builds the draft, the engine row is gone.
    out = await _send(
        client, 2, {"type": "phil9000/learned_create", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is True, out
    assert out["result"]["automation_id"] == "end_of_work_day"
    assert str(out["result"]["entity_id"]).startswith("automation.")
    assert reload_behaviours(hass) == []

    out = await _send(client, 3, {"type": "phil9000/behaviours"})
    assert out["result"]["behaviours"] == []
    (row,) = out["result"]["native_automations"]
    assert row["id"] == "end_of_work_day"
    assert row["source"] == "learned"
    assert row["missing"] is False
    assert row["enabled"] is True
    assert row["origin"] == 0  # no sightings at creation time

    # Creating twice: the engine row is gone, so the retry is a clean error
    # (no second automation, no crash).
    out = await _send(
        client, 4, {"type": "phil9000/learned_create", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is False
    assert "unknown behaviour" in out["error"]["message"]


async def test_candidate_without_draft_authors_on_demand(
    hass: HomeAssistant, hass_ws_client, tmp_path
) -> None:
    """A candidate with no draft previews nothing and refuses Create — until the
    on-demand Propose step (`learned_author`) authors it through the switch,
    after which Create lands a native automation built from that draft."""
    from homeassistant.setup import async_setup_component

    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    # the deterministic draft of an action-less pattern announces via a
    # placeholder; register it so Create's full re-validation accepts the draft
    hass.services.async_register("persistent_notification", "create", lambda call: None)
    seed_behaviours(hass, end_of_work_day(status=BehaviourStatus.CANDIDATE))
    hass.states.async_set(OFFICE, "on")
    hass.states.async_set(KITCHEN, "off")
    await setup_entry(hass)

    client = await hass_ws_client(hass)
    out = await _send(client, 1, {"type": "phil9000/behaviours"})
    listed = out["result"]["behaviours"][0]
    assert listed["preview"] is None
    assert "No automation drafted" in listed["preview_error"]
    # the payload carries the authoring switch and the audit window
    assert out["result"]["llm_available"] is False
    assert out["result"]["window_days"] >= 1

    # No draft: Create and the legacy confirm both refuse, pointing at Propose.
    out = await _send(
        client, 2, {"type": "phil9000/learned_create", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is False
    assert "no proposal draft" in out["error"]["message"]
    out = await _send(
        client,
        3,
        {"type": "phil9000/set_status", "behaviour_id": "end_of_work_day", "status": "confirmed"},
    )
    assert out["success"] is False
    assert "no proposal draft" in out["error"]["message"]
    # Review #5 (F1): a create-gate refusal is NOT "no such behaviour" — the
    # panel distinguishes retryable (propose first) from a missing row.
    assert out["error"]["code"] == "not_supported"

    # On-demand authoring (deterministic — no model configured) fills a draft.
    out = await _send(
        client,
        4,
        {
            "type": "phil9000/learned_author",
            "behaviour_id": "end_of_work_day",
            "mode": "deterministic",
        },
    )
    assert out["success"] is True
    assert out["result"]["authored_by"] == "deterministic"
    out = await _send(client, 5, {"type": "phil9000/behaviours"})
    listed = out["result"]["behaviours"][0]
    assert listed["preview"] and "persistent_notification.create" in listed["preview_yaml"]

    # Create now lands a native automation built from exactly that draft.
    out = await _send(
        client, 6, {"type": "phil9000/learned_create", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is True
    out = await _send(client, 7, {"type": "phil9000/behaviours"})
    assert [r["id"] for r in out["result"]["native_automations"]] == ["end_of_work_day"]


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

    # Review #6: the same unknown id through learned_create — the F1
    # routing split must hold in the sibling handler too.
    out = await _send(client, 98, {"type": "phil9000/learned_create", "behaviour_id": "nope"})
    assert out["success"] is False
    assert out["error"]["code"] == "not_found"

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
    behaviour = end_of_work_day()  # a CONFIRMED row is just data now (Phase 4)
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
    from custom_components.phil9000.analysis import log_run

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

    log_run(runtime, "info", "Run started (manual)")
    push = await client.receive_json()
    assert push["id"] == 2 and push["type"] == "event"
    assert push["event"]["message"] == "Run started (manual)"
    assert push["event"]["level"] == "info"

    log_run(runtime, "error", "Run failed: boom")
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
    assert reload_behaviours(hass)[0].occurrences == 0  # nothing tallies live any more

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
    # The engine retired in Phase 4: the feed proves observation, and no
    # occurrence counter moves any more.
    assert reload_behaviours(hass)[0].occurrences == 0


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
    assert runtime.behaviours["end_of_work_day"].status is BehaviourStatus.CONFIRMED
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


async def test_record_propose_refusal_leaves_a_log_trace(
    hass: HomeAssistant, hass_ws_client, caplog
) -> None:
    """A refused Propose must be logged, not just answered.

    The refusals raised before ``llm_pass`` (the preamble, the compile gate,
    the empty-session guards) write no analysis-log entry, so the panel banner
    was the only record — and while ``_refresh()`` cleared that banner, a
    refusal looked like "nothing happened, no logs". The handler now leaves a
    trace whatever the panel does.
    """
    await setup_entry(hass)
    client = await hass_ws_client(hass)
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    with caplog.at_level("INFO", logger="custom_components.phil9000.ws_recording"):
        out = await _send(client, 2, {"type": "phil9000/record_propose"})

    assert out["success"] is False
    assert "at least one trigger" in out["error"]["message"]
    assert any("recording proposal refused" in r.message for r in caplog.records), caplog.text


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


async def test_record_native_propose_and_create(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """The migration end to end: demonstrate → propose → a staged NATIVE
    proposal → Create → a real HA automation, live and firing — no restart."""
    from homeassistant.setup import async_setup_component

    calls = capture_calls(hass, "switch", "turn_on")
    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    agent = _FakeRecordAgent(NATIVE_REPLY_CHAIN)
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    client = await hass_ws_client(hass)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]

    def engine_behaviours() -> dict:
        return runtime.behaviours

    assert (await _send(client, 3, {"type": "phil9000/record_clear"}))["success"] is True

    await _record_morning_demo(hass, client, base=5)

    out = await _send(client, 10, {"type": "phil9000/record_propose"})
    assert out["success"] is True, out
    proposal = out["result"]["proposal"]
    assert proposal["native"] is True
    # meaningful name derived from the demonstration (no LLM involved)
    assert proposal["name"] == "Office presence on → turn on desk"
    assert any(OFFICE in line for line in proposal["summary"])  # the demo trigger

    # In-card refine: the user narrows the routine; the reply is YAML again.
    agent.reply = (
        f"triggers:\n  - platform: state\n    entity_id: {OFFICE}\n"
        '    to: "on"\n'
        "actions:\n  - action: switch.turn_on\n    target:\n"
        "      entity_id: switch.desk\n"
        "conditions:\n  - condition: state\n"
        f"    entity_id: {OFFICE}\n"
        '    state: "on"\n'
    )
    out = await _send(
        client, 11, {"type": "phil9000/record_refine", "message": "only while occupied"}
    )
    assert out["success"] is True, out
    snapshot = await _send(client, 12, {"type": "phil9000/record_status"})
    refined = snapshot["result"]["proposal"]
    assert refined["native"] is True and refined["config"].get("conditions")

    # Create automation is the gate: nothing existed in HA before it.
    out = await _send(client, 13, {"type": "phil9000/record_save"})
    assert out["success"] is True, out
    automation_id = out["result"]["behaviour_id"]
    assert automation_id.startswith("rec-")
    assert out["result"]["entity_id"] and out["result"]["entity_id"].startswith("automation.")

    # A real native automation landed: file, entity, registry.
    with open(hass.config.path("automations.yaml"), encoding="utf-8") as fh:
        stored = fh.read()
    assert "alias: P9000 - Office presence on → turn on desk" in stored
    assert engine_behaviours() == {}  # nothing engine-side; HA runs it
    assert runtime.recording.proposal is None  # session cleared

    # ...and it fires live: native triggers need genuine state-machine
    # events, so move OFFICE for real (reset first — the capture left it
    # on) and the desk is switched on by the REAL automation.
    replay_entity = out["result"]["entity_id"]
    assert replay_entity and hass.states.get(replay_entity) is not None
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    assert len(calls) == 1

    # The hit counter followed the live run (counted off automation_triggered
    # events, persisted on the registry row).
    out = await _send(client, 14, {"type": "phil9000/behaviours"})
    row = next(r for r in out["result"]["native_automations"] if r["id"] == automation_id)
    assert row["hits"] == 1
    await flush_saves(hass)  # counts persist debounced, not per-firing
    import yaml as yaml_mod

    with open(hass.config.path("phil9000", "native_automations.yaml"), encoding="utf-8") as fh:
        stored_rows = yaml_mod.safe_load(fh)["automations"]
    assert next(r for r in stored_rows if r["id"] == automation_id)["hits"] == 1


async def test_refine_behaviour_command(
    hass: HomeAssistant,
    hass_ws_client,
    tmp_path,
    monkeypatch,  # noqa: ANN001
) -> None:
    """Refining a created NATIVE automation stages a revision: the live
    automation is untouched until Create automation applies it in place."""
    from homeassistant.setup import async_setup_component

    from custom_components.phil9000.automation_writer import async_get_item

    _native_env(hass, tmp_path)  # first: seed_behaviours follows config_dir
    seed_behaviours(hass, end_of_work_day())  # a legacy id for the refusal case
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    capture_calls(hass, "switch", "turn_on")
    agent = _FakeRecordAgent(NATIVE_REPLY)
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    client = await hass_ws_client(hass)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    # Create the automation end to end first: demonstration → propose → Create.
    automation_id = await _recording_with_native_proposal(
        hass, client, start_id=2, agent_reply=NATIVE_REPLY
    )
    out = await _send(client, 6, {"type": "phil9000/record_save"})
    assert out["success"] is True, out
    baseline = await async_get_item(hass, automation_id)
    assert baseline is not None and "conditions" not in baseline

    # Refine sends the STORED config and the request; the reply is staged.
    agent.reply = NATIVE_REPLY + (
        f'conditions:\n  - condition: state\n    entity_id: {OFFICE}\n    state: "on"\n'
    )
    out = await _send(
        client,
        7,
        {
            "type": "phil9000/refine_behaviour",
            "behaviour_id": automation_id,
            "message": "only while occupied",
        },
    )
    assert out["success"] is True, out
    assert "only while occupied" in agent.calls[-1]
    assert "switch.desk" in agent.calls[-1]  # HA's stored config was shown
    assert await async_get_item(hass, automation_id) == baseline  # untouched
    assert runtime.recording.proposal_id == automation_id
    out = await _send(client, 8, {"type": "phil9000/record_status"})
    assert out["result"]["proposal_revises"] == "Office presence on → turn on desk"

    # A further refine works straight from the card: it edits the staged
    # revision, still without touching the automation.
    agent.reply = NATIVE_REPLY + (
        f"conditions:\n  - condition: state\n    entity_id: {OFFICE}\n"
        '    state: "on"\n    for:\n      minutes: 5\n'
    )
    out = await _send(
        client, 9, {"type": "phil9000/record_refine", "message": "hold on 5 minutes first"}
    )
    assert out["success"] is True, out
    staged = out["result"]["proposal"]
    assert staged["native"] is True and staged["automation_id"] == automation_id
    assert staged["config"]["conditions"][0]["for"] == {"minutes": 5}
    assert await async_get_item(hass, automation_id) == baseline  # still untouched

    # Create applies the staged revision in place: same id, one registry row.
    runtime.native_automations[0].hits = 2  # pretend it fired twice since Create
    out = await _send(client, 10, {"type": "phil9000/record_save"})
    assert out["success"] is True, out
    assert out["result"]["behaviour_id"] == automation_id
    applied = await async_get_item(hass, automation_id)
    assert applied is not None and applied != baseline and applied["id"] == automation_id
    assert applied["conditions"][0]["for"] == {"minutes": 5}
    assert len(runtime.native_automations) == 1
    assert runtime.native_automations[0].hits == 2  # refinements keep the counter
    assert runtime.recording.proposal is None and runtime.recording.proposal_id is None

    # Discarding a parked revision must NOT touch the live automation.
    agent.reply = NATIVE_REPLY
    out = await _send(
        client,
        11,
        {
            "type": "phil9000/refine_behaviour",
            "behaviour_id": automation_id,
            "message": "back to basics",
        },
    )
    assert out["success"] is True, out
    out = await _send(client, 12, {"type": "phil9000/record_clear"})
    assert out["success"] is True
    assert runtime.recording.proposal is None
    assert await async_get_item(hass, automation_id) == applied  # the discard changed nothing

    # Unknown ids refuse: refine is registry-only since refactor
    # 1.8 retired the legacy JSON pipeline (red-probe: pre-1.8 these came
    # back as "no behaviour … to refine" / "only recorded automations…").
    out = await _send(
        client,
        13,
        {"type": "phil9000/refine_behaviour", "behaviour_id": "rec-missing", "message": "x"},
    )
    assert (
        out["success"] is False and "proposed then created, or dismissed" in out["error"]["message"]
    )
    out = await _send(
        client,
        14,
        {"type": "phil9000/refine_behaviour", "behaviour_id": "end_of_work_day", "message": "x"},
    )
    assert (
        out["success"] is False and "proposed then created, or dismissed" in out["error"]["message"]
    )


async def test_learned_refine_and_create_keeps_provenance(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """Refine + Create of a LEARNED automation preserves provenance (D15):
    the registry row and native_automations.yaml keep ``source: learned``
    (the card keeps its Learn-tab home), the id and the hit counter."""
    from homeassistant.setup import async_setup_component

    from custom_components.phil9000.automation_writer import async_get_item

    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    from custom_components.phil9000 import learned

    behaviour.draft = learned.build_behaviour_draft(
        behaviour,
        allowed_entities={OFFICE, KITCHEN, "switch.desk"},
        service_exists=lambda domain, service: True,
    )
    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    capture_calls(hass, "persistent_notification", "create")
    capture_calls(hass, "switch", "turn_on")
    agent = _FakeRecordAgent(NATIVE_REPLY)
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    seed_behaviours(hass, behaviour)
    hass.states.async_set(OFFICE, "on")
    hass.states.async_set(KITCHEN, "off")
    hass.states.async_set("switch.desk", "off")
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    client = await hass_ws_client(hass)

    # Create the learned automation, then bump its counter like a live week.
    out = await _send(
        client, 1, {"type": "phil9000/learned_create", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is True, out
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    assert runtime.native_automations[0].source == "learned"
    runtime.native_automations[0].hits = 3

    # Refine stages a revision of the live automation...
    agent.reply = NATIVE_REPLY + (
        f'conditions:\n  - condition: state\n    entity_id: {OFFICE}\n    state: "on"\n'
    )
    out = await _send(
        client,
        2,
        {
            "type": "phil9000/refine_behaviour",
            "behaviour_id": "end_of_work_day",
            "message": "only while occupied",
        },
    )
    assert out["success"] is True, out
    # ...and Create applies it in place — provenance and counter survive.
    out = await _send(client, 3, {"type": "phil9000/record_save"})
    assert out["success"] is True, out
    applied = await async_get_item(hass, "end_of_work_day")
    assert applied is not None and applied.get("conditions")
    row = runtime.native_automations[0]
    assert row.source == "learned"
    assert row.hits == 3
    stored = next(r for r in native_rows(hass) if r.id == "end_of_work_day")
    assert stored.source == "learned"
    # It stays a Learn-tab row: the panel groups on the persisted source.
    out = await _send(client, 4, {"type": "phil9000/behaviours"})
    (listed,) = out["result"]["native_automations"]
    assert listed["source"] == "learned"


async def test_record_save_refuses_when_the_refined_row_is_gone(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """Review #8 F2: a staged refine edits a registry row it never re-checks
    at Create. If the row was deleted meanwhile (another tab), the old code
    minted a NEW automation with an empty demo — the session of a pure
    refine holds no captures, so provenance and teaching evidence vanished
    silently and the nightly's reserved trigger keys stopped recognising
    the row."""
    from homeassistant.setup import async_setup_component

    from custom_components.phil9000.automation_writer import async_get_item

    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    from custom_components.phil9000 import learned

    behaviour.draft = learned.build_behaviour_draft(
        behaviour,
        allowed_entities={OFFICE, KITCHEN, "switch.desk"},
        service_exists=lambda domain, service: True,
    )
    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    capture_calls(hass, "persistent_notification", "create")
    capture_calls(hass, "switch", "turn_on")
    agent = _FakeRecordAgent(NATIVE_REPLY)
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    seed_behaviours(hass, behaviour)
    hass.states.async_set(OFFICE, "on")
    hass.states.async_set(KITCHEN, "off")
    hass.states.async_set("switch.desk", "off")
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    client = await hass_ws_client(hass)

    out = await _send(
        client, 1, {"type": "phil9000/learned_create", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is True, out
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]

    agent.reply = NATIVE_REPLY + (
        f'conditions:\n  - condition: state\n    entity_id: {OFFICE}\n    state: "on"\n'
    )
    out = await _send(
        client,
        2,
        {
            "type": "phil9000/refine_behaviour",
            "behaviour_id": "end_of_work_day",
            "message": "only while occupied",
        },
    )
    assert out["success"] is True, out
    # Another tab deletes the automation after the revision was staged.
    out = await _send(
        client, 3, {"type": "phil9000/native_delete", "automation_id": "end_of_work_day"}
    )
    assert out["success"] is True, out

    out = await _send(client, 4, {"type": "phil9000/record_save"})
    assert out["success"] is False, out
    assert "no longer exists" in out["error"]["message"]
    # Nothing was created — no empty-demo row, no HA config entry — and the
    # staged revision is untouched so the user can discard it explicitly.
    assert runtime.native_automations == []
    assert await async_get_item(hass, "end_of_work_day") is None
    assert runtime.recording.proposal is not None


async def test_record_save_refuses_after_the_demonstrated_trigger_is_cleared(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """Review #8 F2 residual: clearing the trigger bucket AFTER staging
    reaches the same empty-evidence guard — and the message must describe
    that path too, not only the vanished-refinement-target one."""
    from homeassistant.setup import async_setup_component

    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, "switch.desk"]})
    capture_calls(hass, "switch", "turn_on")
    agent = _FakeRecordAgent(NATIVE_REPLY)
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    client = await hass_ws_client(hass)
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True
    await _recording_with_native_proposal(hass, client, 2, NATIVE_REPLY)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]

    (trigger,) = runtime.recording.triggers
    out = await _send(
        client,
        10,
        {"type": "phil9000/record_remove", "kind": "trigger", "item_id": trigger.item_id},
    )
    assert out["success"] is True, out

    out = await _send(client, 11, {"type": "phil9000/record_save"})
    assert out["success"] is False, out
    message = out["error"]["message"]
    assert "no demonstrated trigger" in message  # the cleared-bucket wording
    assert "no longer exists" in message  # the vanished-row wording
    # The proposal survives for an explicit discard either way.
    assert runtime.recording.proposal is not None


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
    assert runtime.behaviours == {}
    assert list(reload_behaviours(hass)) == []

    # Deleting twice fails with the evidence, without touching anything.
    out = await _send(
        client, 3, {"type": "phil9000/delete_behaviour", "behaviour_id": "end_of_work_day"}
    )
    assert out["success"] is False and "no behaviour" in out["error"]["message"]


async def test_record_save_direct_builds_a_native_automation(
    hass: HomeAssistant, hass_ws_client, tmp_path
) -> None:
    """Agent-less households: Create automation writes an HA automation that
    reproduces the demonstration exactly — no LLM involved."""
    from homeassistant.setup import async_setup_component

    calls = capture_calls(hass, "switch", "turn_on")
    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    client = await hass_ws_client(hass)
    assert (await _send(client, 3, {"type": "phil9000/record_clear"}))["success"] is True

    await _record_morning_demo(hass, client, base=5)

    # Without a proposal, plain save refuses and points at the panel flow.
    out = await _send(client, 20, {"type": "phil9000/record_save"})
    assert out["success"] is False and out["error"]["code"] == "not_supported"

    out = await _send(client, 21, {"type": "phil9000/record_save", "direct": True})
    assert out["success"] is True, out
    automation_id = out["result"]["behaviour_id"]
    assert automation_id.startswith("rec-")

    # The derived (not placeholder) name, prefixed, is what HA gets.

    # The native item reproduces the demonstration: both triggers, one action.
    with open(hass.config.path("automations.yaml"), encoding="utf-8") as fh:
        stored = fh.read()
    import yaml as yaml_mod

    items = yaml_mod.safe_load(stored)
    ours = next(i for i in items if i["id"] == automation_id)
    assert ours["alias"] == "P9000 - Office presence on → turn on desk"  # derived + prefixed
    assert [t["entity_id"] for t in ours["triggers"]] == [OFFICE, KITCHEN]
    assert [a.get("action") for a in ours["actions"]] == ["switch.turn_on"]

    # ...and it runs live: replay the morning, the desk is switched on.
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 26, 18, 0, tzinfo=UTC))
    _fire_state_changed(hass, KITCHEN, "off", "on", datetime(2026, 11, 26, 18, 1, tzinfo=UTC))
    await hass.async_block_till_done()
    # Queued (the multi-trigger normalisation): each firing runs the action —
    # turn_on twice is harmless, whereas 'single' could silently drop one.
    assert len(calls) == 2


# -- enable/disable from the panel ------------------------------------------------


async def test_native_set_enabled_pauses_and_resumes(
    hass: HomeAssistant, hass_ws_client, tmp_path
) -> None:
    """Disable stops the automation in HA (no runs); Enable resumes it."""
    from homeassistant.setup import async_setup_component

    from custom_components.phil9000.automation_writer import async_lookup_entity_id

    calls = capture_calls(hass, "switch", "turn_on")
    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    client = await hass_ws_client(hass)
    assert (await _send(client, 3, {"type": "phil9000/record_clear"}))["success"] is True
    await _record_morning_demo(hass, client, base=5)
    out = await _send(client, 21, {"type": "phil9000/record_save", "direct": True})
    assert out["success"] is True, out
    automation_id = out["result"]["behaviour_id"]
    entity_id = async_lookup_entity_id(hass, automation_id)
    assert entity_id and hass.states.get(entity_id) is not None

    out = await _send(
        client,
        30,
        {"type": "phil9000/native_set_enabled", "automation_id": automation_id, "enabled": False},
    )
    assert out["success"] is True, out
    assert out["result"]["enabled"] is False
    paused = hass.states.get(entity_id)
    assert paused is not None and paused.state == "off"

    # Paused: the demonstration no longer runs the action.
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 26, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    assert calls == []

    out = await _send(
        client,
        31,
        {"type": "phil9000/native_set_enabled", "automation_id": automation_id, "enabled": True},
    )
    assert out["success"] is True, out
    assert out["result"]["enabled"] is True
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 26, 18, 5, tzinfo=UTC))
    await hass.async_block_till_done()
    assert len(calls) == 1

    # Unknown automations and HA-only automations are refused, not guessed.
    out = await _send(
        client,
        32,
        {"type": "phil9000/native_set_enabled", "automation_id": "rec-nope001", "enabled": False},
    )
    assert out["success"] is False and out["error"]["code"] == "not_found"


# -- the user-typed name wins over derived/model names --------------------------


async def test_record_save_user_name_wins(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """The name field on the card (typed or direct) beats the suggestion;
    the HA alias is prefixed exactly once."""
    from homeassistant.setup import async_setup_component

    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, "switch.desk"]})
    capture_calls(hass, "switch", "turn_on")
    client = await hass_ws_client(hass)
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    # Direct (no-AI) path with a typed name.
    await _send(client, 2, {"type": "phil9000/record_mode", "mode": "trigger"})
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    await _send(client, 3, {"type": "phil9000/record_mode", "mode": "action"})
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    await hass.async_block_till_done()
    out = await _send(
        client,
        4,
        {"type": "phil9000/record_save", "direct": True, "name": "Morning desk"},
    )
    assert out["success"] is True, out
    direct_id = out["result"]["behaviour_id"]
    import yaml as yaml_mod

    with open(hass.config.path("automations.yaml"), encoding="utf-8") as fh:
        ours = next(i for i in yaml_mod.safe_load(fh) if i["id"] == direct_id)
    assert ours["alias"] == "P9000 - Morning desk"

    # Proposal path: the typed name beats both the model alias and the derive.
    agent = _FakeRecordAgent('{"alias": "Model name"}')
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    assert (await _send(client, 10, {"type": "phil9000/record_clear"}))["success"] is True
    await _send(client, 11, {"type": "phil9000/record_mode", "mode": "trigger"})
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    await _send(client, 12, {"type": "phil9000/record_mode", "mode": "action"})
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    await hass.async_block_till_done()
    out = await _send(client, 13, {"type": "phil9000/record_propose"})
    assert out["success"] is True, out
    assert out["result"]["proposal"]["name"] == "Model name"  # the model's alias still shows
    out = await _send(client, 14, {"type": "phil9000/record_save", "name": "My routine"})
    assert out["success"] is True, out
    with open(hass.config.path("automations.yaml"), encoding="utf-8") as fh:
        ours = next(i for i in yaml_mod.safe_load(fh) if i["id"] == out["result"]["behaviour_id"])
    assert ours["alias"] == "P9000 - My routine"


async def test_record_save_keeps_a_user_chosen_recorded_routine_name(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """Review #8 F5: "Recorded routine" used to be a sentinel — Create
    re-derived the name whenever the staged name equalled it, so a user who
    genuinely named their routine that got silently renamed. Staging now
    marks defaulted names with name_defaulted; the string itself no longer
    triggers a rename."""
    import yaml as yaml_mod
    from homeassistant.setup import async_setup_component

    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, "switch.desk"]})
    capture_calls(hass, "switch", "turn_on")
    client = await hass_ws_client(hass)

    # A model honouring "call it Recorded routine" puts it in the alias.
    agent = _FakeRecordAgent('{"alias": "Recorded routine"}')
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True
    await _recording_with_native_proposal(hass, client, 2, agent.reply)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    # An alias is a choice: the marker says the name was NOT defaulted.
    assert runtime.recording.proposal["name"] == "Recorded routine"
    assert runtime.recording.proposal["name_defaulted"] is False

    out = await _send(client, 20, {"type": "phil9000/record_save"})
    assert out["success"] is True, out
    with open(hass.config.path("automations.yaml"), encoding="utf-8") as fh:
        ours = next(i for i in yaml_mod.safe_load(fh) if i["id"] == out["result"]["behaviour_id"])
    assert ours["alias"] == "P9000 - Recorded routine"  # red pre-fix: renamed away


async def test_record_save_proposal_without_marker_keeps_its_name(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """v0.20.1 diet: the marker is the whole rule. The pre-v0.19.2 leniency
    (a staged proposal WITHOUT name_defaulted fell back to deriving when the
    name equalled the placeholder) is gone — a staged name is a staged name,
    even a hand-edited "Recorded routine"."""
    import yaml as yaml_mod
    from homeassistant.setup import async_setup_component

    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, "switch.desk"]})
    capture_calls(hass, "switch", "turn_on")
    client = await hass_ws_client(hass)

    agent = _FakeRecordAgent('{"alias": "Model name"}')
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True
    await _recording_with_native_proposal(hass, client, 2, agent.reply)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    # Hand-strip the marker and set the old sentinel name: nothing may
    # second-guess that name any more.
    runtime.recording.proposal.pop("name_defaulted")
    runtime.recording.proposal["name"] = "Recorded routine"

    out = await _send(client, 20, {"type": "phil9000/record_save"})
    assert out["success"] is True, out
    with open(hass.config.path("automations.yaml"), encoding="utf-8") as fh:
        ours = next(i for i in yaml_mod.safe_load(fh) if i["id"] == out["result"]["behaviour_id"])
    assert ours["alias"] == "P9000 - Recorded routine"  # honoured, not re-derived


# -- the event ring in the activity feed ---------------------------------------


async def test_activity_merges_the_event_ring(
    hass: HomeAssistant, hass_ws_client, monkeypatch
) -> None:
    """Presses join the feed even though the recorder never holds them."""
    await setup_entry(hass, data={CONF_ENTITIES: ["event.bedside_button"]})
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    # The feed window-filters ring rows at read time (168h), so the presses
    # must be relative to now — a fixed date rots once it ages out of the
    # window (this test went red exactly that way, a week after writing).
    at = datetime.now(UTC) - timedelta(hours=2)
    runtime.event_rows.extend(
        [
            {
                "entity_id": "event.bedside_button",
                "at": at.isoformat(),
                "old_state": None,
                "new_state": "toggle",
                "event": True,
            },
            {
                "entity_id": "event.bedside_button",
                "at": (at + timedelta(seconds=30)).isoformat(),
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


# The reply matches the demonstration exactly: one recorded trigger
# (the office presence), the recorded action. A trigger never demonstrated
# (e.g. the kitchen sensor) is refused by the whitelist — that is the point.
NATIVE_REPLY = (
    "triggers:\n"
    f"  - platform: state\n    entity_id: {OFFICE}\n"
    '    to: "on"\n'
    "actions:\n"
    "  - action: switch.turn_on\n"
    "    target:\n"
    "      entity_id: switch.desk\n"
    "mode: single\n"
)

# For the two-trigger morning demo: equivalence demands the proposal trigger
# on EXACTLY the recorded trigger entities — both of them.
NATIVE_REPLY_CHAIN = (
    "triggers:\n"
    f"  - platform: state\n    entity_id: {OFFICE}\n"
    '    to: "on"\n'
    f"  - platform: state\n    entity_id: {KITCHEN}\n"
    '    to: "on"\n'
    "actions:\n"
    "  - action: switch.turn_on\n"
    "    target:\n"
    "      entity_id: switch.desk\n"
    "mode: single\n"
)


def _native_env(hass, tmp_path) -> None:  # noqa: ANN001
    """Config dir (standard include layout) + the automation component."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "configuration.yaml").write_text("automation: !include automations.yaml\n")
    (config_dir / "automations.yaml").write_text("[]\n")
    hass.config.config_dir = str(config_dir)


async def _recording_with_native_proposal(
    hass: HomeAssistant, client, start_id: int, agent_reply: str
) -> str:
    """Capture a real trigger + action, propose natively, return the id."""
    await _send(client, start_id, {"type": "phil9000/record_mode", "mode": "trigger"})
    _fire_state_changed(hass, OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC))
    await hass.async_block_till_done()
    await _send(client, start_id + 1, {"type": "phil9000/record_mode", "mode": "action"})
    _fire_state_changed(hass, "switch.desk", "off", "on", datetime(2026, 11, 25, 18, 2, tzinfo=UTC))
    await hass.async_block_till_done()
    out = await _send(client, start_id + 2, {"type": "phil9000/record_propose"})
    assert out["success"] is True, out
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    return str(runtime.recording.proposal_id)


async def test_record_save_gates(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:
    """Save refuses without a staged proposal; after Create the session is
    spent (a second save fails instead of double-applying)."""
    from homeassistant.setup import async_setup_component

    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    capture_calls(hass, "switch", "turn_on")
    assert (await _send(await hass_ws_client(hass), 1, {"type": "phil9000/record_clear"}))[
        "success"
    ] is True
    client = await hass_ws_client(hass)

    out = await _send(client, 20, {"type": "phil9000/record_save"})
    assert out["success"] is False and "no proposal" in out["error"]["message"]

    agent = _FakeRecordAgent(NATIVE_REPLY)
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    automation_id = await _recording_with_native_proposal(
        hass, client, start_id=21, agent_reply=NATIVE_REPLY
    )
    out = await _send(client, 30, {"type": "phil9000/record_save"})
    assert out["success"] is True and out["result"]["behaviour_id"] == automation_id

    out = await _send(client, 31, {"type": "phil9000/record_save"})
    assert out["success"] is False and "no proposal" in out["error"]["message"]


async def test_record_discard_clears_the_staged_proposal(
    hass: HomeAssistant, hass_ws_client, tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    """Discard throws the staged native proposal away; nothing is written."""
    from homeassistant.setup import async_setup_component

    seed_behaviours(hass)
    _native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "switch.desk"]})
    capture_calls(hass, "switch", "turn_on")  # registration: the validator checks it
    agent = _FakeRecordAgent(NATIVE_REPLY)
    monkeypatch.setattr(agent_module, "async_call_agent", agent)
    client = await hass_ws_client(hass)
    runtime = hass.data[DOMAIN][hass.config_entries.async_entries(DOMAIN)[0].entry_id]
    assert (await _send(client, 1, {"type": "phil9000/record_clear"}))["success"] is True

    proposal_id = await _recording_with_native_proposal(
        hass, client, start_id=2, agent_reply=NATIVE_REPLY
    )
    assert runtime.recording.proposal is not None

    out = await _send(client, 5, {"type": "phil9000/record_clear"})
    assert out["success"] is True
    assert runtime.recording.proposal is None and runtime.recording.proposal_id is None
    with open(hass.config.path("automations.yaml"), encoding="utf-8") as fh:
        stored = fh.read()
    assert proposal_id not in stored  # nothing was ever written to HA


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


async def test_set_notes_persists_on_a_candidate(hass: HomeAssistant, hass_ws_client) -> None:
    """Notes saved before Propose persist on the engine row (the learned
    counterpart of the recording notes box; they ride into the author prompt)."""
    seed_behaviours(hass, end_of_work_day(status=BehaviourStatus.CANDIDATE))
    await setup_entry(hass)
    client = await hass_ws_client(hass)

    out = await _send(
        client,
        1,
        {
            "type": "phil9000/set_notes",
            "behaviour_id": "end_of_work_day",
            "notes": "  weekdays only  ",
        },
    )
    assert out["success"] is True
    assert reload_behaviours(hass)[0].notes == "weekdays only"  # trimmed on save

    # Clearing works too, and an unknown id is refused rather than swallowed.
    out = await _send(
        client, 2, {"type": "phil9000/set_notes", "behaviour_id": "end_of_work_day", "notes": ""}
    )
    assert reload_behaviours(hass)[0].notes == ""
    out = await _send(
        client, 3, {"type": "phil9000/set_notes", "behaviour_id": "nope", "notes": "x"}
    )
    assert out["success"] is False


async def test_event_feed_survives_naive_and_broken_timestamps(
    hass: HomeAssistant, tmp_path
) -> None:
    """F1 regression: a hand-edited (or root-edited) events_ring.yaml may
    carry naive ISO timestamps. They parsed, then the aware-cutoff comparison
    raised TypeError — which the handler did not catch, killing the feed.
    Naive rows now read as UTC; unparseable ones are skipped.

    The config dir is redirected to tmp_path: fixture teardown unloads the
    entry, and the unload flush persists the runtime's rows — fake rows must
    never reach the shared default testing_config dir (they would load into
    every later test's ring and clobber its history).
    """
    from custom_components.phil9000.websocket_api import _event_feed

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    now = datetime.now(UTC)
    runtime.event_rows.clear()
    runtime.event_rows.extend(
        [
            # naive but recent -> kept (read as UTC)
            {
                "entity_id": OFFICE,
                "at": now.replace(tzinfo=None).isoformat(),
                "old_state": None,
                "new_state": "press",
                "event": True,
            },
            # naive and older than the window -> filtered, no crash
            {
                "entity_id": OFFICE,
                "at": (now - timedelta(days=30)).replace(tzinfo=None).isoformat(),
                "old_state": None,
                "new_state": "press",
                "event": True,
            },
            {"entity_id": OFFICE, "at": "nonsense", "new_state": "press", "event": True},
            {"entity_id": OFFICE, "new_state": "press", "event": True},  # missing at
        ]
    )
    rows = _event_feed(runtime)
    assert len(rows) == 1
    assert rows[0]["at"] == now.replace(tzinfo=None).isoformat()
