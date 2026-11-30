"""Scratch probe: does the recording debounce fire via async_fire_time_changed?"""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.phil9000.const import DOMAIN
from tests.helpers import OFFICE, flush_saves, set_state, setup_entry


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    return None


async def test_probe(hass: HomeAssistant, tmp_path) -> None:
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
    recording_file = Path(hass.config.path("phil9000", "recording.yaml"))
    print("BEFORE:", runtime._recording_save_pending, "FILE:", recording_file.exists())
    await flush_saves(hass)
    print("AFTER:", runtime._recording_save_pending, "FILE:", recording_file.exists())
