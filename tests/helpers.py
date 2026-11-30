"""Shared helpers for the HA-harness tests (see tests/test_integration.py)."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant, ServiceCall, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.phil9000.const import CONF_ENTITIES, DOMAIN
from custom_components.phil9000.models import Behaviour, BehaviourStatus, BehaviourStep
from custom_components.phil9000.yaml_store import BehaviourStore

OFFICE = "binary_sensor.office_presence"
KITCHEN = "binary_sensor.kitchen_presence"


async def flush_saves(hass: HomeAssistant) -> None:
    """Advance past the debounced behaviours.yaml save (occurrence bumps)."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=60))
    await hass.async_block_till_done()


# A fake service domain used to spy on action execution.
ACTION_DOMAIN = "test_automation"
ACTION_SERVICE = "capture"
ACTION_TARGET = "test.target_entity"


def behaviours_path(hass: HomeAssistant) -> Path:
    return Path(hass.config.path("phil9000", "behaviours.yaml"))


def native_env(hass: HomeAssistant, tmp_path) -> None:  # noqa: ANN001
    """Point hass at a config dir with the standard automations.yaml include.

    The native writer needs a real config dir; automation component tests
    also set the component up ({``automation``: []}) right after this.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "configuration.yaml").write_text("automation: !include automations.yaml\n")
    (config_dir / "automations.yaml").write_text("[]\n")
    hass.config.config_dir = str(config_dir)


def native_rows(hass: HomeAssistant) -> list:
    from custom_components.phil9000.yaml_store import NativeAutomationStore

    return NativeAutomationStore(
        Path(hass.config.path("phil9000", "native_automations.yaml"))
    ).load()


def seed_behaviours(hass: HomeAssistant, *behaviours) -> None:
    BehaviourStore(behaviours_path(hass)).save(list(behaviours))


def reload_behaviours(hass: HomeAssistant):
    return BehaviourStore(behaviours_path(hass)).load()


def capture_calls(hass: HomeAssistant, domain: str, service: str) -> list[ServiceCall]:
    calls: list[ServiceCall] = []
    hass.services.async_register(domain, service, calls.append)
    return calls


def capture_events(hass: HomeAssistant, event_type: str) -> list[dict]:
    events: list[dict] = []
    hass.bus.async_listen(event_type, lambda ev: events.append(dict(ev.data)))
    return events


async def setup_entry(
    hass: HomeAssistant,
    options: dict | None = None,
    data: dict | None = None,
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        source=SOURCE_USER,
        data=data or {CONF_ENTITIES: [OFFICE, KITCHEN]},
        options=options or {},
        unique_id=DOMAIN,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _fire_state_changed(
    hass: HomeAssistant, entity_id: str, old: str, new: str, when: datetime
) -> None:
    hass.bus.async_fire(
        "state_changed",
        {
            "entity_id": entity_id,
            "old_state": State(entity_id, old, {}, last_changed=when),
            "new_state": State(entity_id, new, {}, last_changed=when),
        },
    )


def set_state(hass: HomeAssistant, entity_id: str, new: str) -> None:
    """Change state through HA's real state machine.

    Native automations only fire on genuine state_changed events, so replay
    tests must move the state machine itself — the synthetic
    ``_fire_state_changed`` events above suit the legacy engine but native
    triggers ignore them.
    """
    hass.states.async_set(entity_id, new)


async def fire_evening(hass: HomeAssistant, day: int) -> None:
    """Office off at 17:30, kitchen on at 17:32 on a November 2026 weekday."""
    evening = datetime(2026, 11, day, 17, 30, tzinfo=UTC)
    _fire_state_changed(hass, OFFICE, "on", "off", evening)
    _fire_state_changed(hass, KITCHEN, "off", "on", evening.replace(minute=32))
    await hass.async_block_till_done()


END_OF_WORK_DAY_ID = "end_of_work_day"


def end_of_work_day(status: BehaviourStatus = BehaviourStatus.CONFIRMED) -> Behaviour:
    """Office presence off → kitchen presence on within 5 min, weekdays 16:00–19:00.

    Moved here from custom_components.phil9000.seed (refactor 1.5): zero
    production imports — only tests and the root demo script (main.py) use it.
    """
    return Behaviour(
        id=END_OF_WORK_DAY_ID,
        name="End of work day",
        description=(
            "You left the office and appeared in the kitchen shortly after, "
            "on weekday late afternoons."
        ),
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=300),
        ],
        weekdays={1, 2, 3, 4, 5},
        time_start=time(16, 0),
        time_end=time(19, 0),
        status=status,
    )
