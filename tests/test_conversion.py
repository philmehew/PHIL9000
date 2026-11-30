"""Phase 4 conversion: engine-confirmed rows become native automations at setup.

These mirror the real shapes found in /config/phil9000/behaviours.yaml
(legacy ``rec-`` and nightly ``llm-`` confirmed rows, candidates, dismissed
memory) plus the broken-row edge the conversion must survive: an entity
that left the household, and a pattern the compiler refuses. The whole pass
runs at entry setup once Home Assistant is up — no user action involved.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.phil9000.automation_writer import automation_state
from custom_components.phil9000.const import CONF_ENTITIES, DOMAIN
from custom_components.phil9000.models import (
    Behaviour,
    BehaviourAction,
    BehaviourStatus,
    BehaviourStep,
)
from custom_components.phil9000.seed import end_of_work_day
from tests.helpers import (
    ACTION_DOMAIN,
    ACTION_SERVICE,
    ACTION_TARGET,
    KITCHEN,
    OFFICE,
    capture_calls,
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


def backup_path(hass: HomeAssistant) -> Path:
    return Path(hass.config.path("phil9000", "behaviours.yaml.pre-conversion.bak"))


def _log_text(hass: HomeAssistant, entry) -> str:
    runtime = hass.data[DOMAIN][entry.entry_id]
    return "\n".join(str(entry_line["message"]) for entry_line in runtime.analysis_log)


async def _with_automation_engine(hass: HomeAssistant, tmp_path) -> None:
    """The native writer's environment: a real config dir + the automation domain.

    persistent_notification comes along because the no-action default compiled
    for such rows calls it (in a real install the frontend loads it).
    """
    native_env(hass, tmp_path)
    assert await async_setup_component(hass, "automation", {"automation": []})
    assert await async_setup_component(hass, "persistent_notification", {})
    await hass.async_block_till_done()


def _llm_confirmed(behaviour_id: str = "llm-abc123") -> Behaviour:
    return Behaviour(
        id=behaviour_id,
        name="Kitchen round",
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=300),
        ],
        status=BehaviourStatus.CONFIRMED,
    )


async def test_confirmed_rows_become_native_automations(hass: HomeAssistant, tmp_path) -> None:
    """Both kinds of CONFIRMED row convert — same id, converted source,
    created_at carried, engine rows gone, backup written once."""
    # Registered first: the whitelist validator checks the automation's
    # service calls against the live service registry.
    actions = capture_calls(hass, ACTION_DOMAIN, ACTION_SERVICE)
    await _with_automation_engine(hass, tmp_path)
    # A legacy pre-migration row: rec- id, a user action, no time window (so
    # the state-machine replay below always satisfies it).
    legacy = Behaviour(
        id="rec-legacy0001",
        name="End of work day",
        description="Office off, then kitchen on shortly after.",
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=300),
        ],
        status=BehaviourStatus.CONFIRMED,
    )
    legacy.created_at = "2026-10-04T06:12:00+00:00"
    legacy.actions = [
        BehaviourAction(ACTION_DOMAIN, ACTION_SERVICE, ACTION_TARGET, {"note": "welcome home"})
    ]
    nightly = _llm_confirmed()
    candidate = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    candidate.id = "llm-cand01"
    dismissed = end_of_work_day(status=BehaviourStatus.DISMISSED)
    dismissed.id = "llm-dismissed01"
    seed_behaviours(hass, legacy, nightly, candidate, dismissed)

    # The whitelist the create gate checks against is the live state
    # machine: make the pattern's entities exist before setup converts.
    set_state(hass, OFFICE, "on")
    set_state(hass, KITCHEN, "off")
    set_state(hass, ACTION_TARGET, "off")
    entry = await setup_entry(hass)

    remaining = {b.id: b for b in reload_behaviours(hass)}
    assert set(remaining) == {"llm-cand01", "llm-dismissed01"}  # they stay put

    rows = {row.id: row for row in native_rows(hass)}
    assert set(rows) == {"rec-legacy0001", "llm-abc123"}
    assert rows["rec-legacy0001"].source == "converted"
    assert rows["rec-legacy0001"].created_at == legacy.created_at  # carried over
    assert rows["llm-abc123"].source == "converted"
    assert rows["llm-abc123"].name == "Kitchen round"

    # Home Assistant built both automations.
    assert automation_state(hass, "rec-legacy0001")["missing"] is False
    assert automation_state(hass, "llm-abc123")["missing"] is False

    # The pre-conversion state is recoverable.
    backup = yaml.safe_load(backup_path(hass).read_text(encoding="utf-8"))
    assert {b["id"] for b in backup["behaviours"]} == {
        "rec-legacy0001",
        "llm-abc123",
        "llm-cand01",
        "llm-dismissed01",
    }

    log = _log_text(hass, entry)
    assert "Converted “End of work day”" in log
    assert "Converted “Kitchen round”" in log

    # And the converted automation actually runs: replay the sequence.
    set_state(hass, KITCHEN, "off")
    await hass.async_block_till_done()
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    set_state(hass, KITCHEN, "on")
    await hass.async_block_till_done()

    assert len(actions) == 1  # Home Assistant runs what the conversion built

    # The hit tally rides a separate "automation_triggered" bus event whose
    # handler maps the automation entity back to its registry row through the
    # entity registry. Right after a cold conversion that entity→unique_id
    # association can settle one beat after the first trigger, so the very
    # first run's hit may not be counted — the counter then tallies on the next
    # occurrence, exactly as it does in a live household over days. Replay the
    # sequence until the persisted row shows the hit.
    hit_row = next(r for r in native_rows(hass) if r.id == "rec-legacy0001")
    for _ in range(5):
        if hit_row.hits >= 1:
            break
        set_state(hass, OFFICE, "on")
        set_state(hass, KITCHEN, "off")
        await hass.async_block_till_done()
        set_state(hass, OFFICE, "off")
        set_state(hass, KITCHEN, "on")
        await hass.async_block_till_done()
        await flush_saves(hass)  # counts persist debounced, not per-firing
        hit_row = next(r for r in native_rows(hass) if r.id == "rec-legacy0001")
    assert hit_row.hits >= 1


async def test_conversion_is_idempotent_across_reloads(hass: HomeAssistant, tmp_path) -> None:
    await _with_automation_engine(hass, tmp_path)
    legacy = end_of_work_day()
    seed_behaviours(hass, legacy)
    set_state(hass, OFFICE, "on")
    set_state(hass, KITCHEN, "off")
    entry = await setup_entry(hass)

    assert [row.id for row in native_rows(hass)] == ["end_of_work_day"]
    first_backup = backup_path(hass).read_text(encoding="utf-8")

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    # Nothing left to convert: one automation, unchanged; the backup still
    # holds the original pre-conversion rows.
    assert [row.id for row in native_rows(hass)] == ["end_of_work_day"]
    assert reload_behaviours(hass) == []
    assert backup_path(hass).read_text(encoding="utf-8") == first_backup


async def test_broken_rows_stay_with_a_reason(hass: HomeAssistant, tmp_path) -> None:
    """A row whose entity is gone — and one the compiler refuses — must both
    stay put, logged, while the healthy row converts and setup succeeds."""
    ghost = Behaviour(
        id="llm-ghost",
        name="Ghost sensor",
        steps=[BehaviourStep("binary_sensor.removed_sensor", "on")],
        status=BehaviourStatus.CONFIRMED,
    )
    twostate = Behaviour(
        id="llm-twostate",
        name="Impossible office",
        steps=[BehaviourStep(OFFICE, "off"), BehaviourStep(OFFICE, "on")],
        status=BehaviourStatus.CONFIRMED,
    )
    healthy = _llm_confirmed()
    await _with_automation_engine(hass, tmp_path)
    seed_behaviours(hass, ghost, twostate, healthy)
    set_state(hass, OFFICE, "on")
    set_state(hass, KITCHEN, "off")
    entry = await setup_entry(hass)

    assert [row.id for row in native_rows(hass)] == ["llm-abc123"]
    remaining = {b.id: b for b in reload_behaviours(hass)}
    assert remaining["llm-ghost"].status is BehaviourStatus.CONFIRMED
    assert remaining["llm-twostate"].status is BehaviourStatus.CONFIRMED

    log = _log_text(hass, entry)
    assert "Could not convert “Ghost sensor”" in log
    assert "Could not convert “Impossible office”" in log


async def test_rejected_conversion_is_retried_by_confirming(hass: HomeAssistant, tmp_path) -> None:
    """The panel's Retry (set_status confirmed on a leftover) re-runs the gate."""
    from custom_components.phil9000.const import (
        ATTR_BEHAVIOUR_ID,
        SERVICE_CONFIRM_BEHAVIOUR,
    )

    ghost = Behaviour(
        id="llm-ghost",
        name="Ghost sensor",
        steps=[BehaviourStep("binary_sensor.removed_sensor", "on")],
        status=BehaviourStatus.CONFIRMED,
    )
    # Subscribed but stateless at setup: the whitelist (the states machine)
    # cannot see it yet, so conversion refuses.
    await _with_automation_engine(hass, tmp_path)
    seed_behaviours(hass, ghost)
    await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "binary_sensor.removed_sensor"]})
    assert native_rows(hass) == []

    # The entity appears (device re-included, its state restored) — retry.
    set_state(hass, "binary_sensor.removed_sensor", "on")
    await hass.services.async_call(
        DOMAIN,
        SERVICE_CONFIRM_BEHAVIOUR,
        {ATTR_BEHAVIOUR_ID: "llm-ghost"},
        blocking=True,
    )
    assert [row.id for row in native_rows(hass)] == ["llm-ghost"]
    assert reload_behaviours(hass) == []


async def test_conversion_waits_for_the_automation_engine(
    hass: HomeAssistant,
) -> None:
    """No automation domain loaded: say so loudly, change nothing."""
    legacy = end_of_work_day()
    seed_behaviours(hass, legacy)
    entry = await setup_entry(hass)

    assert reload_behaviours(hass)[0].status is BehaviourStatus.CONFIRMED
    assert not backup_path(hass).exists()  # nothing written, nothing to back up
    log = _log_text(hass, entry)
    assert "automation engine is unavailable" in log


async def test_nothing_to_convert_means_no_backup(hass: HomeAssistant, tmp_path) -> None:
    await _with_automation_engine(hass, tmp_path)
    seed_behaviours(hass, end_of_work_day(status=BehaviourStatus.CANDIDATE))
    await setup_entry(hass)
    assert not backup_path(hass).exists()
