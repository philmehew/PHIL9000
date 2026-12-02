"""End-to-end: a legacy device-trigger press builds an automation that FIRES.

The 2026-12-01 incident regression probe, whole-pipe: fake button device →
PHIL9000's press watch → Record capture (config carried) → deterministic
build → HA's own writer/validator/reload → a press fires the live automation
through the device-trigger platform — and a press of the OTHER subtype does
not. On the shipped 0.19.2 code this test fails: the build emitted a
``platform: state`` trigger for the synthesized ``event.*`` name, no entity
owns that name, and the automation never ran.

The fake stands in for the integration's device-automation platform: attach
registers callbacks, "pressing" calls every callback attached for that
(device, subtype) — exactly the fan-out a real integration performs.
"""

from __future__ import annotations

from typing import Any

import pytest
import voluptuous as vol
from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.core import Context, HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.phil9000.automation_writer import async_set_automation
from custom_components.phil9000.const import CONF_ENTITIES, DOMAIN
from custom_components.phil9000.recording import direct_native_automation
from tests.helpers import setup_entry

pytest.importorskip("pytest_homeassistant_custom_component")


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


class FakeButtonPlatform:
    """The integration side of the device-trigger platform, plus the presses."""

    TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend({}, extra=vol.ALLOW_EXTRA)

    def __init__(self) -> None:
        self.attached: list[tuple[dict[str, Any], Any]] = []

    async def async_attach_trigger(
        self, hass: HomeAssistant, config: dict[str, Any], action: Any, trigger_info: Any
    ) -> Any:  # noqa: ANN001 — (variables, context) -> Awaitable
        self.attached.append((dict(config), action))
        return lambda: None

    async def press(self, hass: HomeAssistant, device_id: str, subtype: str) -> None:
        """Fan the press out the way the integration does: every attached
        trigger for this (device, subtype) runs."""
        for config, action in list(self.attached):
            if config["device_id"] == device_id and config.get("subtype") == subtype:
                await action({}, Context())


@pytest.fixture
def fake_button_platform(monkeypatch) -> FakeButtonPlatform:  # noqa: ANN001
    """Route every device-automation platform lookup to the fake.

    Both namespaces that imported the getter (trigger dispatch and config
    validation) are patched, so PHIL9000's watch, HA's validator and live
    automations all talk to the same fake.
    """
    import homeassistant.components.device_automation as da_root
    import homeassistant.components.device_automation.helpers as da_helpers
    import homeassistant.components.device_automation.trigger as da_trigger

    platform = FakeButtonPlatform()

    async def fake_get_platform(hass, domain, automation_type):  # noqa: ANN001, ARG001
        return platform

    monkeypatch.setattr(da_root, "async_get_device_automation_platform", fake_get_platform)
    monkeypatch.setattr(da_helpers, "async_get_device_automation_platform", fake_get_platform)
    monkeypatch.setattr(da_trigger, "async_get_device_automation_platform", fake_get_platform)
    return platform


async def _make_button(hass: HomeAssistant) -> str:
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain="mqtt", entry_id="mqtt_entry")
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id="mqtt_entry", identifiers={("mqtt", "beehive")}
    )
    registry.async_update_device(device.id, name_by_user="Beehive Button")
    return device.id


async def _patch_enumeration(monkeypatch, device_id: str) -> None:  # noqa: ANN001
    import custom_components.phil9000.device_triggers as press_watcher

    async def fake_get(hass_, automation_type, device_ids=None):  # noqa: ANN001, ARG001
        return {
            device_id: [
                {
                    "platform": "device",
                    "domain": "fakedev",
                    "device_id": device_id,
                    "type": "action",
                    "subtype": subtype,
                }
                for subtype in ("on", "off")
            ]
        }

    monkeypatch.setattr(press_watcher.device_automation, "async_get_device_automations", fake_get)


@pytest.fixture
async def live_automation_hass(hass, tmp_path):  # noqa: ANN001
    """A running HA with an isolated config dir and the automation component.

    Same standard layout the writer tests use: the automation domain IS
    automations.yaml via the include, so the targeted reload re-reads it.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "configuration.yaml").write_text("automation: !include automations.yaml\n")
    (config_dir / "automations.yaml").write_text("[]")
    hass.config.config_dir = str(config_dir)
    assert await async_setup_component(hass, "automation", {"automation": []})
    await hass.async_block_till_done()
    return hass


async def test_demonstrated_button_press_fires_a_real_automation(
    live_automation_hass,  # noqa: ANN001,F821
    monkeypatch,  # noqa: ANN001
    fake_button_platform: FakeButtonPlatform,
) -> None:
    """Record on → desk on; Create; press the button; the desk turns on.

    No PHIL9000 code runs when the automation fires: Home Assistant wired
    it onto the device-trigger stream itself, exactly like the editor does.
    """
    hass = live_automation_hass
    device_id = await _make_button(hass)
    await _patch_enumeration(monkeypatch, device_id)

    calls: list[dict[str, Any]] = []
    hass.services.async_register(
        "switch", "turn_on", lambda service: calls.append(dict(service.data))
    )

    entry = await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()

    # -- the demonstration: one press, one deliberate action.
    runtime.recording.set_mode("trigger")
    await fake_button_platform.press(hass, device_id, "on")
    await hass.async_block_till_done()
    assert [t.entity_id for t in runtime.recording.triggers] == ["event.beehive_button_action"]
    assert runtime.recording.triggers[0].trigger_config == {
        "platform": "device",
        "domain": "fakedev",
        "device_id": device_id,
        "type": "action",
        "subtype": "on",
    }

    hass.states.async_set("switch.desk", "off")
    runtime.recording.set_mode("action")
    hass.states.async_set("switch.desk", "on")
    await hass.async_block_till_done()

    # -- Create: the deterministic build, then HA's own write path.
    config = direct_native_automation(runtime.recording, press_triggers=runtime.press_triggers)
    automation_id = "rec-e2etest0001"
    await async_set_automation(hass, {"id": automation_id, "alias": "P9000 Beehive", **config})
    await hass.async_block_till_done()

    # -- press: the integration fans out; the AUTOMATION's own attached
    # trigger runs the action. PHIL9000 contributes nothing here.
    calls.clear()
    pressed = [
        (cfg, action)
        for cfg, action in fake_button_platform.attached
        if cfg.get("subtype") == "on" and cfg.get("id") == "d1"  # the automation's trigger
    ]
    assert pressed, "the created automation attached its device trigger"
    for _cfg, action in pressed:
        await action({}, Context())
    await hass.async_block_till_done()
    assert calls == [{"entity_id": ["switch.desk"]}]  # the selector normalises to a list

    # A press of the OTHER subtype must not run it: the subtype filter lives
    # inside the trigger, so the integration never even calls it.
    pressed_off = [action for cfg, action in fake_button_platform.attached if cfg.get("id") == "d1"]
    assert len(pressed_off) == 1
    calls.clear()
    await fake_button_platform.press(hass, device_id, "off")
    await hass.async_block_till_done()
    assert calls == []


async def test_writer_refuses_a_device_trigger_for_an_unknown_device(
    hass: HomeAssistant,
    fake_button_platform: FakeButtonPlatform,
) -> None:
    """HA's own validator is the device-existence gate for every create path:
    a device trigger naming a device Home Assistant does not have is refused
    before anything is written (no second PHIL9000 check to drift)."""
    assert await async_setup_component(hass, "automation", {"automation": []})
    with pytest.raises(Exception, match="Unknown device"):
        await async_set_automation(
            hass,
            {
                "id": "rec-ghosttest001",
                "alias": "P9000 Ghost",
                "mode": "single",
                "triggers": [
                    {
                        "platform": "device",
                        "domain": "fakedev",
                        "device_id": "no_such_device",
                        "type": "action",
                        "subtype": "on",
                    }
                ],
                "actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}],
            },
        )
    from custom_components.phil9000.automation_writer import async_get_item

    assert await async_get_item(hass, "rec-ghosttest001") is None
