"""Server-side adapter for native Home Assistant automations.

PHIL9000 creates and manages real HA automations through HA's own machinery:
the automation config item is validated with HA's own
`automation.config.async_validate_config_item` (the validator the frontend's
editor uses), written atomically into ``automations.yaml``, and applied with
an ``automation.reload`` service call (targeted at the item's id).

HA owns the runtime and the storage — this module only writes items and
reads state. Every public function takes ``hass`` so the HA test harness can
exercise the real path end to end.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_AUTOMATION_DOMAIN = "automation"

# The automation component's reload service accepts {id: ...} to re-apply a
# single item (the exact post-write hook HA's own edit view runs).
_RELOAD_SERVICE = "reload"


def _automations_path(hass: HomeAssistant) -> Path:
    from homeassistant.config import AUTOMATION_CONFIG_PATH  # function-local import

    return Path(hass.config.path(AUTOMATION_CONFIG_PATH))


def _read_items(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or []
    return [dict(item) for item in raw]


def _write_items(path: Path, items: list[dict[str, Any]]) -> None:
    """Atomic write, mirroring HA's own yaml_store style."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(items, fh, allow_unicode=True, sort_keys=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


async def async_validate_item(hass: HomeAssistant, item: dict[str, Any]) -> None:
    """Validate with HA's own automation validator; raises on any problem.

    ``item`` must be a full automation config (id, alias, trigger, action, ...).
    """
    from homeassistant.components.automation.config import (  # function-local import
        async_validate_config_item,
    )

    await async_validate_config_item(hass, item.get("id", ""), item)


async def async_set_automation(hass: HomeAssistant, item: dict[str, Any]) -> str:
    """Create or replace one automation item and apply it; returns its id.

    The write is atomic and the (re)load is targeted at the item, so other
    automations are untouched; a validation failure raises before anything
    is written. The reload is called exactly once: if it raises, the item is
    still written (HA's next reload applies it) but the error surfaces —
    silently retrying would deadlock HA's reload helper, which never resets
    its in-flight flag when a reload handler raises.
    """
    item_id = str(item["id"])
    await async_validate_item(hass, item)
    path = _automations_path(hass)
    items = [i for i in _read_items(path) if str(i.get("id")) != item_id]
    items.append(item)
    _write_items(path, items)
    await hass.services.async_call(
        _AUTOMATION_DOMAIN, _RELOAD_SERVICE, {"id": item_id}, blocking=True
    )
    return item_id


async def async_delete_automation(hass: HomeAssistant, item_id: str) -> bool:
    """Remove one automation item; returns whether it existed.

    A targeted reload of the deleted id makes HA drop the entity; the item
    is gone from automations.yaml either way.
    """
    path = _automations_path(hass)
    items = _read_items(path)
    kept = [i for i in items if str(i.get("id")) != item_id]
    if len(kept) == len(items):
        return False
    _write_items(path, kept)
    await hass.services.async_call(
        _AUTOMATION_DOMAIN, _RELOAD_SERVICE, {"id": item_id}, blocking=True
    )
    return True


def async_get_item(hass: HomeAssistant, item_id: str) -> dict[str, Any] | None:
    """The current stored config for one automation id (read-only, sync)."""
    for item in _read_items(_automations_path(hass)):
        if str(item.get("id")) == item_id:
            return item
    return None


def async_lookup_entity_id(hass: HomeAssistant, item_id: str) -> str | None:
    """The automation entity HA created for this item id, if any."""
    from homeassistant.helpers import entity_registry as er  # function-local import

    registry = er.async_get(hass)
    return registry.async_get_entity_id(_AUTOMATION_DOMAIN, _AUTOMATION_DOMAIN, item_id)


def automation_state(hass: HomeAssistant, item_id: str) -> dict[str, Any]:
    """Live HA state for the automation: enabled, last fired, entity id.

    ``missing`` means the item exists but HA has no entity for it (deleted
    or disabled in HA), which the panel surfaces as drift.
    """
    entity_id = async_lookup_entity_id(hass, item_id)
    if entity_id is None:
        return {"in_ha": False, "missing": True, "enabled": None, "last_fired": None}
    state = hass.states.get(entity_id)
    if state is None:
        return {
            "in_ha": True,
            "missing": True,
            "entity_id": entity_id,
            "enabled": None,
            "last_fired": None,
        }
    last = state.attributes.get("last_triggered")
    return {
        "in_ha": True,
        "missing": False,
        "entity_id": entity_id,
        "enabled": state.state == "on",
        "last_fired": last.isoformat() if last else None,
    }
