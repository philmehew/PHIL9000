"""Naming and filtering rules for presses delivered by device triggers.

Pure Python — no Home Assistant imports (guarded by tests/test_purity.py).

Legacy button devices (MQTT/Zigbee2MQTT remotes, older ZHA and deconz
devices) deliver presses through Home Assistant's *device-trigger* platform —
the mechanism automations use — rather than the state machine or the event
bus. PHIL9000 attaches to those triggers (see device_triggers.py) and needs a
stable identity for them, because presses have no entity: they become
pseudo ``event.<device>_<action>`` rows, so the observable ``event`` domain,
the panel, Record, detection and the digest all treat a legacy press exactly
like a native event entity.

Naming mirrors what integrations do when they *do* expose event entities:
MQTT-style remotes report one stream of typed actions ("the action entity"),
while button-per-subtype platforms (ZHA, deconz, Shelly) report one identity
per button with the press kind as the event type.

The synthesized id is a BOOKKEEPING NAME only — no integration provides that
entity, so nothing may compile a ``platform: state`` trigger against it. What
actually fires such a press is the device trigger config
(:func:`device_trigger_config`), which capture must carry alongside it.
"""

from __future__ import annotations

import json
import re

# Trigger types worth observing: deliberate human actions on a device.
# Compared as word-prefixes, so "button_short_press", "double_tap",
# "rotate_left", "gesture_swipe" all match. State-ish triggers
# ("turned_on", "changed_states") and sensor events a motion sensor exposes
# as triggers (already covered by the sensor's state changes) do not.
PRESS_HINTS = (
    "action",
    "press",
    "tap",
    "click",
    "hold",
    "rotat",
    "shake",
    "flip",
    "swipe",
    "gesture",
    "drag",
    "toggle",
    "knob",
    "dial",
    "long",
    "short",
    "double",
    "triple",
    "multi",
    "button",
)

# Whole-string exclusions: power/state triggers that duplicate plain state
# changes and would bury real presses.
STATE_TRIGGER_TYPES = frozenset({"changed_states", "turned_on", "turned_off", "is_on", "is_off"})

# Trigger *domains* that only sense the world. HA core's sensor device-trigger
# platform offers one trigger per sensor *device class*, so a weather
# station's pressure sensor enumerates as type="pressure" — which word-matches
# the "press" hint and is no press at all (the incident of 2026-12-13: such a
# attach fails on every startup AND every debounced rescan, ~2000 log lines
# in three days). Physical presses arrive via the integration domains
# (mqtt, zha, deconz, …), never through a sensing domain's own trigger
# platform; this mirrors IGNORED_TRIGGER_DOMAINS for the whole-sense side.
IGNORED_TRIGGER_TYPE_DOMAINS = frozenset({"sensor", "binary_sensor"})

# Trigger *domains* never observed. HA core's button integration turns every
# button.* entity (update-install, identify, restart…) into a "pressed"
# trigger — virtual buttons that automations press (circular noise), and
# whose attachment is a raw state trigger with no to-condition, so every
# button entity's state restore after a restart fires it. Physical presses
# arrive via the integration domains (mqtt, zha, deconz, …), never "button";
# this mirrors the state path's rule that the button domain is unobservable.
IGNORED_TRIGGER_DOMAINS = frozenset({"button"})


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"[_\s\-]+", text.lower()) if word]


def is_press_trigger(trigger_type: str, subtype: str = "") -> bool:
    """Whether a device trigger describes a human action worth observing."""
    text = f"{trigger_type} {subtype}".strip().lower()
    if not text or trigger_type.lower() in STATE_TRIGGER_TYPES:
        return False
    return any(word.startswith(hint) for word in _words(text) for hint in PRESS_HINTS)


def slugify(name: str) -> str:
    """Entity-id-safe slug: "Front Room Remote" -> "front_room_remote"."""
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")


def press_identity(device_name: str, trigger_type: str, subtype: str = "") -> tuple[str, str]:
    """``(entity_id, event_type)`` for one device-trigger firing.

    ``trigger_type == "action"`` is the MQTT/Zigbee2MQTT shape, where the
    *subtype* is the action itself (``toggle``, ``press_middle``): the device
    gets one identity ``event.<device>_action`` and the subtype is the event
    type — exactly how Zigbee2MQTT names its native event entities.
    Everything else (``button_short_press`` + ``button_1`` in ZHA, deconz,
    Shelly) is per-button: the subtype names the button, the type (minus its
    boilerplate prefix) names the press kind.
    """
    base = slugify(device_name) or "device"
    ttype = (trigger_type or "").lower()
    if ttype == "action":
        return f"event.{base}_action", subtype or "action"
    event_type = re.sub(r"^(?:remote_)?(?:button_)+", "", ttype) or subtype or "press"
    entity_id = f"event.{base}_{slugify(subtype or ttype)}"
    return entity_id, event_type


_DEVICE_TRIGGER_PLATFORM = "device"


def device_trigger_config(
    trigger_type: str, subtype: str, domain: str, device_id: str
) -> dict[str, str]:
    """The trigger config a demonstration of this press showed, verbatim.

    This is the block the automation editor writes for a legacy button and the
    only thing that fires it: Home Assistant hands it to the integration, which
    wires the automation onto the device's press stream. Capture must keep it —
    reduced to the synthesized ``event.*`` name the press is unbuildable (see
    :func:`press_identity`).
    """
    config = {"platform": _DEVICE_TRIGGER_PLATFORM}
    for key, value in (("domain", domain), ("device_id", device_id), ("type", trigger_type)):
        if value:
            config[key] = value
    if subtype:
        config["subtype"] = subtype
    return config


_EVENT_ENTITY_PREFIX = "event."


def is_event_entity(entity_id: str) -> bool:
    """True for entities that report firings through a state attribute.

    HA's ``event`` domain keeps the *timestamp* of the last firing as its
    state and carries the firing kind (``on``, ``double_press``…) in the
    ``event_type`` state attribute. Every route that turns a press into a
    trigger — the learned compiler and the direct build — must branch on
    THIS predicate so the ``event_type`` treatment cannot drift: a ``to:``
    or state-condition match on the kind string is dead forever.
    """
    return entity_id.startswith(_EVENT_ENTITY_PREFIX)


def jinja_str(value: str) -> str:
    """One state value as a Jinja string literal, safe whatever it holds.

    json.dumps emits a double-quoted literal escaping " and \\ (the escapes
    Jinja's own string syntax understands), so a to_state carrying an
    apostrophe — a media_player source "Bob's Phone" is a real one — can
    neither close the literal early nor quietly change meaning. Entity ids
    need no treatment: every caller whitelists them through
    subscriptions.is_valid_entity_id.
    """
    return json.dumps(value, ensure_ascii=False)
