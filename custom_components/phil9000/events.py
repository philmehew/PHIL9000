"""Observation ingest: event bus, device-trigger presses and fan-out
(split from __init__.py, refactor 2.2).

Every live observation enters through one of the handlers here and flows
to the feed, the event ring and the recording capture — all guarded
against the unload window. The setup code in __init__ wires these up and
owns the bus subscriptions.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .activity import is_feed_noise
from .const import (
    EVENT_RING_LIMIT,
)
from .models import (
    Observation,
)
from .recording import is_actionable_capture

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import Event, HomeAssistant

    from .runtime import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)


# -- observation → feed, ring and recording ----------------------------------


def _event_handler(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
):  # noqa: ANN202
    """Translate state_changed events into the feed and the recording session."""
    from homeassistant.core import callback  # function-local: purity guard

    @callback
    def handle_event(event: Event) -> None:
        if runtime.stopped:
            return  # unload window: HA has not unsubscribed us yet (see async_unload_entry)
        new_state = event.data.get("new_state")
        entity_id = event.data["entity_id"]
        if new_state is None:  # entity removed
            return
        if entity_id.startswith("event."):
            # Event entities do mirror their last event type as state, but
            # repeat firings of the same type write no state row at all:
            # the "event"-bus listener owns that domain (see
            # _event_bus_handler), so handling state rows here would both
            # double and thin the press history.
            return
        old_state = event.data.get("old_state")
        if old_state is not None and old_state.state == new_state.state:
            # Attribute-only change: it would flood the activity feed
            # (chatty sensors update attributes constantly).
            return
        observation = Observation(
            entity_id=entity_id,
            new_state=new_state.state,
            old_state=old_state.state if old_state else None,
            timestamp=new_state.last_changed,
        )
        observed = runtime.subscriptions.matches(entity_id, runtime.is_noise)
        mode = runtime.recording.mode
        if not observed and mode != "action":
            return  # unobserved: not in the feed, nothing to capture
        if observed:
            _publish_activity(runtime, observation)
            if mode is not None:
                _capture_recording(hass, runtime, mode, observation)
        else:
            # Action capture on an unobserved entity: a deliberate change to a
            # device the user chose to replay later. Capture only.
            _capture_recording(hass, runtime, "action", observation)

    return handle_event


def _ingest_press(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    entity_id: str,
    event_name: str,
    when: datetime,
) -> None:
    """Feed one press (event entity or legacy device trigger) into everything.

    Ring buffer (history), live feed and recording capture, with
    ``new_state = event type`` (single/double/toggle/…).
    """
    observation = Observation(
        entity_id=entity_id,
        new_state=event_name,
        old_state=None,  # an event has no previous state
        timestamp=when,
    )
    row = {
        "entity_id": entity_id,
        "at": observation.timestamp.isoformat(),
        "old_state": None,
        "new_state": event_name,
        "event": True,
    }
    runtime.event_rows.append(row)
    del runtime.event_rows[:-EVENT_RING_LIMIT]
    runtime.schedule_event_save(hass)
    _push_activity_row(runtime, row)
    if runtime.recording.mode is not None:
        # Presses are always real activity: skip the state-transition
        # noise rules (there is no previous state to compare against).
        _capture_recording(hass, runtime, runtime.recording.mode, observation, skip_noise=True)


async def _handle_trigger_press(
    hass: HomeAssistant, runtime: Phil9000Runtime, entity_id: str, event_name: str
) -> None:
    """Feed one device-trigger press (legacy remotes) into everything.

    The third ingest path, beside the state-changed and "event" bus
    listeners — so it carries the same unload-window guard (review #8 F1):
    HA may fire an attached trigger while we are tearing down, and an
    unguarded press would re-capture into the popped runtime and re-arm
    the event-save debounce against it.
    """
    if runtime.stopped:
        return  # unload window: same reason as the two bus listeners
    from homeassistant.util import dt as dt_util  # function-local: purity guard

    if not runtime.subscriptions.matches(entity_id, runtime.is_noise):
        return
    _ingest_press(hass, runtime, entity_id, event_name, dt_util.utcnow())


def _event_bus_handler(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
):  # noqa: ANN202
    """Translate event-entity firings (buttons, remotes) into feed rows.

    HA's event-entity contract fires a bus event of type "event" carrying
    ``{entity_id, event_type}`` — the press never touches the state machine,
    so this listener is the only way PHIL9000 can see it.
    """
    from homeassistant.core import callback  # function-local: purity guard

    @callback
    def handle_event(event: Event) -> None:
        if runtime.stopped:
            return  # unload window: HA has not unsubscribed us yet (see async_unload_entry)
        if event.event_type != "event":
            return  # everything else on the bus is not an event-entity firing
        data = event.data or {}
        entity_id = data.get("entity_id")
        event_name = data.get("event_type")
        if not isinstance(entity_id, str) or not isinstance(event_name, str) or not event_name:
            return
        if not runtime.subscriptions.matches(entity_id, runtime.is_noise):
            return
        _ingest_press(hass, runtime, entity_id, event_name, event.time_fired)

    return handle_event


def _hit_counter_handler(hass: HomeAssistant, runtime: Phil9000Runtime):  # noqa: ANN202
    """Count Home Assistant runs of automations PHIL9000 created.

    HA fires ``automation_triggered`` (data: name + entity_id) every time an
    automation runs, but exposes no counter on it. The automation entity's
    registry unique_id is the config item id — which for PHIL9000 automations
    is exactly the registry row id — so the mapping back is direct. Counts
    persist immediately (household automations fire at human frequency; a
    write per hit is cheap) and survive refinements, which rebuild the row
    carrying the counter over.
    """
    from homeassistant.helpers import entity_registry as er  # function-local: purity guard

    async def handle_triggered(event: Event) -> None:
        if runtime.stopped:
            return  # unload window: HA has not unsubscribed us yet (see async_unload_entry)
        entity_id = (event.data or {}).get("entity_id")
        if not isinstance(entity_id, str) or not entity_id.startswith("automation."):
            return
        registry_entry = er.async_get(hass).async_get(entity_id)
        item_id = registry_entry.unique_id if registry_entry is not None else None
        if not item_id:
            return
        record = next((r for r in runtime.native_automations if r.id == item_id), None)
        if record is None:
            return  # an HA automation PHIL9000 did not create
        record.hits += 1
        # In memory immediately, on disk debounced (see schedule_hits_save):
        # the panel reads runtime rows, not the file, and the registry
        # lookup above is a dict read, not IO — the write was the cost.
        runtime.schedule_hits_save(hass)

    return handle_triggered


def _push_activity_row(runtime: Phil9000Runtime, row: dict) -> None:
    """Push one feed row to live activity subscribers (best effort)."""
    for subscriber in list(runtime.activity_subscribers):
        try:
            subscriber(row)
        except Exception:  # noqa: BLE001 — a stale connection must not break observing
            _LOGGER.debug("PHIL9000 activity subscriber failed", exc_info=True)


def _publish_activity(runtime: Phil9000Runtime, observation: Observation) -> None:
    """Push a live feed row to the panel's activity subscribers (best effort)."""
    if not runtime.activity_subscribers:
        return
    if is_feed_noise({"old_state": observation.old_state, "new_state": observation.new_state}):
        return  # availability bookkeeping or no known previous state
    _push_activity_row(
        runtime,
        {
            "entity_id": observation.entity_id,
            "at": observation.timestamp.isoformat(),
            "old_state": observation.old_state,
            "new_state": observation.new_state,
        },
    )


def _capture_recording(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    kind: str,
    observation: Observation,
    *,
    skip_noise: bool = False,
) -> None:
    """Append a live state change (or event firing) to the recording session.

    Saved immediately with the push: a crash mid-demonstration must not
    lose what the user deliberately showed it.
    """
    if kind == "action" and not is_actionable_capture(observation.entity_id):
        # Sensing-only domains (temperature, motion, doors, presence) and the
        # press stream are never a demonstrated action — nothing replays them,
        # and while the user demonstrates real devices they would bury the
        # capture list in noise (live report: action recording "filled with
        # sensor data"). Trigger capture is untouched: sensing is what
        # triggers are made of.
        return
    if not skip_noise and is_feed_noise(
        {"old_state": observation.old_state, "new_state": observation.new_state}
    ):
        # Availability bookkeeping — and HA's startup restore of every known
        # entity (a restored switch writing "off", a first-seen entity's
        # "None -> state") — is never a demonstration: with recording armed
        # across a restart, these walls would bury the real captures.
        return
    runtime.recording.capture(
        kind,
        observation.entity_id,
        observation.old_state,
        observation.new_state,
        observation.timestamp,
    )
    runtime.push_recording()
    # Debounced, like the event ring: an untracked fire-and-forget task can
    # be dropped by shutdown; the unload flush is the guaranteed stop-write.
    runtime.schedule_recording_save(hass)
