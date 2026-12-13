"""Observe presses delivered through Home Assistant's device-trigger platform.

Home Assistant-facing adapter (HA imports at module level are fine here).

Legacy button devices — MQTT/Zigbee2MQTT remotes, older ZHA and deconz
devices — deliver presses through the *device-trigger* platform: the same
mechanism the automation editor uses. No bus event fires and no state changes;
integrations hand the press directly to attached triggers. To see them,
PHIL9000 does exactly what an automation does: enumerate device triggers and
attach an action callback to every press-like one (see presses.py for the
naming and filtering rules). There is no per-device setup: attach happens once
at startup and rescans when devices or entities come and go.

Devices that already expose native ``event.*`` entities are skipped — the
state listener in ``events.py`` owns those (a firing IS a state change on
current HA), and enabling event entities for a device (Zigbee2MQTT's
"expose as event entities") cleanly retires their synthesized ids on the
next rescan.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.components import device_automation
from homeassistant.components.device_automation import DeviceAutomationType
from homeassistant.components.device_automation import trigger as device_trigger_platform
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN
from .presses import (
    IGNORED_TRIGGER_DOMAINS,
    IGNORED_TRIGGER_TYPE_DOMAINS,
    device_trigger_config,
    is_press_trigger,
    press_identity,
)

_LOGGER = logging.getLogger(__name__)

# Fired for one observed press: (synthesized entity_id, event type, trigger
# config). The config is the block that FIRES the press — the same dict an
# automation would carry (platform/domain/device_id/type/subtype) — and the
# only shape a created automation can use for a legacy device, so it must
# reach capture intact (see presses.device_trigger_config).
PressCallback = Callable[[str, str, dict[str, Any]], Awaitable[None]]

# Called after each attach pass with the live (entity_id, kind) -> trigger
# config map, replaced wholesale so removed devices fall out of it.
PressSpecCallback = Callable[[dict[tuple[str, str], dict[str, Any]]], None]

# Registry churn settles quickly; rescanning re-attaches everything, so do it
# once per burst rather than once per added sensor.
RESCAN_DEBOUNCE_SECONDS = 15


def _native_event_entities(entity_registry: er.EntityRegistry, device_id: str) -> bool:
    """Whether a device already exposes event entities (state listener covers it)."""
    return any(
        entry.domain == "event" and entry.disabled_by is None
        for entry in er.async_entries_for_device(entity_registry, device_id)
    )


def _press_action(on_press: PressCallback, entity_id: str, event_type: str, config: dict[str, Any]):  # noqa: ANN202
    """Build the trigger action bound to one press identity.

    A factory rather than a closure in the loop: a loop-body closure would
    late-bind and report every press as the last trigger scanned.
    """

    async def fire(
        variables: Any = None,  # noqa: ARG001 — trigger action signature
        context: Context | None = None,  # noqa: ARG001
    ) -> None:
        await on_press(entity_id, event_type, config)

    return fire


async def async_attach_presses(
    hass: HomeAssistant, on_press: PressCallback
) -> tuple[Callable[[], None], dict[tuple[str, str], dict[str, Any]]]:
    """Attach to every press-like device trigger.

    Returns the detach callable and this pass's map of every observed press
    identity to the trigger config that fires it — the source Create compiles
    device triggers from, so a press is never reduced to its name alone.
    The map is the scan's truth even when individual attaches failed: a known
    config still beats a dead state trigger at Create.
    """
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    unsubs: list[Callable[[], None]] = []
    specs: dict[tuple[str, str], dict[str, Any]] = {}
    # This pass's attach failures: identity -> the exception it raised.
    failures: dict[tuple[str, str], Exception] = {}

    results = await device_automation.async_get_device_automations(
        hass, DeviceAutomationType.TRIGGER
    )
    for device_id, triggers in results.items():
        if not triggers or _native_event_entities(entity_registry, device_id):
            continue
        device = device_registry.async_get(device_id)
        name = (device.name_by_user or device.name) if device else None
        for trigger in triggers:
            domain = str(trigger.get("domain", ""))
            if domain in IGNORED_TRIGGER_DOMAINS:
                continue  # virtual button.* entities: not human presses
            if domain in IGNORED_TRIGGER_TYPE_DOMAINS:
                # A sensor's device-class trigger ("pressure" on a weather
                # station) is sensing, never pressing — and attaching it can
                # only fail (see the constant's rule).
                continue
            trigger_type = str(trigger.get("type", ""))
            subtype = str(trigger.get("subtype", ""))
            if not is_press_trigger(trigger_type, subtype):
                continue
            entity_id, event_type = press_identity(name or device_id, trigger_type, subtype)
            config = device_trigger_config(
                trigger_type, subtype, str(trigger.get("domain", "")), device_id
            )
            specs[(entity_id, event_type)] = config

            try:
                unsubs.append(
                    await device_trigger_platform.async_attach_trigger(
                        hass,
                        dict(trigger),
                        _press_action(on_press, entity_id, event_type, config),
                        {
                            "domain": DOMAIN,
                            "name": "PHIL9000 press listener",
                            "variables": {},
                            "trigger_data": {"id": "", "idx": "", "alias": None},
                            "home_assistant_start": False,
                        },
                    )
                )
            except Exception as err:  # noqa: BLE001 — one bad trigger must not blind us
                failures[(entity_id, event_type)] = err

    if unsubs:
        _LOGGER.info("PHIL9000 observing %d device-trigger button(s)", len(unsubs))
    if failures:
        # One line per pass for the whole failure set. A per-trigger warning
        # spams Home Assistant: the rescan repeats every registry change, so
        # a permanently un-attachable trigger (a renamed device's stale
        # entity reference) produced ~2000 lines in three days. The count is
        # loud where it matters; each identity's exception rides on its own
        # debug line for one triage run with debug logging on.
        _LOGGER.warning(
            "PHIL9000 could not attach %d device trigger(s): %s",
            len(failures),
            ", ".join(sorted(f"{entity_id}={event_type}" for entity_id, event_type in failures)),
        )
        for identity, failure in sorted(failures.items()):
            entity_id, event_type = identity
            _LOGGER.debug(
                "PHIL9000 could not attach device trigger %s=%s",
                entity_id,
                event_type,
                exc_info=failure,
            )

    def detach() -> None:
        for unsub in unsubs:
            unsub()
        unsubs.clear()

    return detach, specs


async def async_start_press_watch(
    hass: HomeAssistant,
    on_press: PressCallback,
    on_specs: PressSpecCallback | None = None,
) -> Callable[[], None]:
    """Attach now and keep attached: rescan on device/entity registry changes.

    ``on_specs`` is handed the live press map after every pass that lands —
    replaced wholesale, so a removed or renamed device (or one that starts
    exposing native event entities) retires its synthesized ids.
    """
    state: dict[str, Callable[[], None] | None] = {"detach": None}
    pending: dict[str, Any] = {"timer": None}
    # stop() ran: nothing may attach again. A rescan armed
    # before unload keeps an HA timer that can fire during the unload
    # window, and its _attach is untracked — stop() cannot cancel a task
    # that is mid-await. Both checkpoints below make the late task undo
    # itself instead of leaving live press listeners on a torn-down runtime.
    stopped = {"flag": False}

    async def _attach() -> None:
        if stopped["flag"]:
            return
        if state["detach"] is not None:
            state["detach"]()
            state["detach"] = None
        detach, specs = await async_attach_presses(hass, on_press)
        if stopped["flag"]:
            detach()  # stop() ran while the scan was in flight: undo
            return
        state["detach"] = detach
        if on_specs is not None:
            # After the stopped guard: a scan that lost the race with unload
            # must not hand its (empty) map to the runtime it just tore down.
            on_specs(specs)

    @callback
    def _rescan(_now: Any) -> None:  # noqa: ARG001
        pending["timer"] = None
        if stopped["flag"]:
            return
        hass.async_create_task(_attach())

    @callback
    def _registry_changed(_event: Event) -> None:  # noqa: ARG001
        if pending["timer"] is not None:
            return
        pending["timer"] = async_call_later(hass, RESCAN_DEBOUNCE_SECONDS, _rescan)

    listener_unsubs = [
        hass.bus.async_listen(event_type, _registry_changed)
        for event_type in ("device_registry_updated", "entity_registry_updated")
    ]

    await _attach()

    def stop() -> None:
        stopped["flag"] = True
        for unsub in listener_unsubs:
            unsub()
        if pending["timer"] is not None:
            pending["timer"]()
            pending["timer"] = None
        if state["detach"] is not None:
            state["detach"]()
            state["detach"] = None

    return stop
