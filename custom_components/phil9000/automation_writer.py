"""Server-side adapter for native Home Assistant automations.

PHIL9000 creates and manages real HA automations through HA's own machinery:
the automation config item is validated with HA's own
`automation.config.async_validate_config_item` (the validator the frontend's
editor uses), written atomically into ``automations.yaml``, and applied with
an ``automation.reload`` service call (targeted at the item's id).

HA owns the runtime and the storage — this module only writes items and
reads state. Every public function takes ``hass`` so the HA test harness can
exercise the real path end to end. ``automations.yaml`` can be large, so all
file IO runs on HA's executor (``async_add_executor_job``), never on the event
loop.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .const import DOMAIN
from .yaml_store import atomic_yaml_dump, log_once, raw_stat_key

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_AUTOMATION_DOMAIN = "automation"

# The automation component's reload service accepts {id: ...} to re-apply a
# single item (the exact post-write hook HA's own edit view runs).
_RELOAD_SERVICE = "reload"


class AutomationBuildError(Exception):
    """HA accepted the config's schema but failed to build the entity."""


def _automations_path(hass: HomeAssistant) -> Path:
    from homeassistant.config import AUTOMATION_CONFIG_PATH  # function-local import

    return Path(hass.config.path(AUTOMATION_CONFIG_PATH))


def _read_items(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or []
    if not isinstance(raw, list):
        # Once per distinct file state, NOT once per read: every create,
        # delete and panel refresh re-reads automations.yaml, so a repeated
        # warning is log spam on the order of the 2026-12-13 attach incident.
        # The key carries the damage's identity (shape + size + mtime); a new
        # kind of damage logs again.
        log_once(
            f"not-a-list:{type(raw).__name__}:{raw_stat_key(path)}",
            "%s is not a list of automations — ignoring its contents",
            path,
        )
        return []
    items: list[dict[str, Any]] = []
    skipped = 0
    for entry in raw:
        # One hand-edited scalar or sequence entry must not crash every
        # create/delete/read path (``dict("x")`` raises): skip it, keep the rest.
        if isinstance(entry, dict):
            items.append(dict(entry))
        else:
            skipped += 1
    if skipped:
        # Counted, keyed by the surviving content: a file whose junk entries
        # never change warns once, not once per read.
        log_once(
            f"non-mapping:{skipped}:{len(items)}:{raw_stat_key(path)}",
            "skipping %d non-mapping entries in %s",
            skipped,
            path,
        )
    return items


def _write_items(path: Path, items: list[dict[str, Any]]) -> None:
    """Atomic YAML write through the shared store primitive (yaml_store)."""
    atomic_yaml_dump(path, items)


def _writer_lock(hass: HomeAssistant) -> asyncio.Lock:
    """One read-modify-write lock per Home Assistant instance.

    Every create/delete/rollback here reads automations.yaml, edits the
    list and writes it back. Two concurrent writers (a panel Create racing
    the nightly, or the hit-counter-free path racing a delete) interleave:
    whoever READS last can WRITE first, silently losing the other's item.
    Lives in hass.data so the lock belongs to (and dies with) its own
    event loop — a module-level asyncio.Lock binds the first loop it sees,
    and a lock outliving its loop is a test-harness footgun.
    """
    lock: asyncio.Lock | None = hass.data.get(f"{DOMAIN}_writer_lock")
    if lock is None:
        lock = asyncio.Lock()
        hass.data[f"{DOMAIN}_writer_lock"] = lock
    return lock


def _remove_item_sync(path: Path, item_id: str) -> None:
    kept = [i for i in _read_items(path) if str(i.get("id")) != item_id]
    _write_items(path, kept)


async def _async_reload(hass: HomeAssistant, item_id: str) -> None:
    """Apply one item by id via HA's targeted automation reload."""
    await hass.services.async_call(
        _AUTOMATION_DOMAIN, _RELOAD_SERVICE, {"id": item_id}, blocking=True
    )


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

    Chain of gates, each HA's own machinery or the teaching whitelist:
    HA's validator runs first (nothing schema-invalid is ever written);
    the whitelist validator runs in the caller. After the targeted reload,
    the entity is verified — HA degrades gracefully to an unavailable
    entity when the config only fails at build time (broken templates), and
    such an item is rolled back out of automations.yaml. The write is
    atomic, other automations are untouched.
    """
    item_id = str(item["id"])
    await async_validate_item(hass, item)
    path = _automations_path(hass)
    async with _writer_lock(hass):
        items = [
            i
            for i in await hass.async_add_executor_job(_read_items, path)
            if str(i.get("id")) != item_id
        ]
        items.append(item)
        await hass.async_add_executor_job(_write_items, path, items)
    try:
        await _async_reload(hass, item_id)
    except Exception as err:  # noqa: BLE001 — roll the file back, never leave a dead entry
        # The item is already written; reload raised (a template HA's validator
        # let through, or a transient error). Remove it so automations.yaml never
        # persists a dead PHIL9000 entry. Do NOT reload again: HA's
        # ReloadServiceHelper leaves its in-flight flag set when a reload handler
        # raises, so a retry would deadlock every later caller. HA's next full
        # reload simply will not see the item.
        async with _writer_lock(hass):
            await hass.async_add_executor_job(_remove_item_sync, path, item_id)
        raise AutomationBuildError(
            f"Home Assistant could not reload the automation "
            f"({type(err).__name__}: {err}) — the item was rolled back"
        ) from err
    entity_id = async_lookup_entity_id(hass, item_id)
    state = hass.states.get(entity_id) if entity_id else None
    if state is None or state.state == "unavailable":
        # HA could not build the automation (late-failing templates and the
        # like): roll the item back out so automations.yaml never holds a dead
        # PHIL9000 entry, then reload again to drop any stale entity (safe here —
        # the previous reload completed, so the helper is not stuck).
        async with _writer_lock(hass):
            await hass.async_add_executor_job(_remove_item_sync, path, item_id)
        try:
            await _async_reload(hass, item_id)
        except Exception:  # noqa: BLE001 — the item IS rolled
            # back; a reload that trips on the way to saying so must not
            # replace AutomationBuildError with its own exception.
            _LOGGER.warning(
                "PHIL9000 rolled back automation %s but its cleanup reload failed",
                item_id,
                exc_info=True,
            )
        raise AutomationBuildError(
            f"Home Assistant could not build the automation (entity "
            f"{'missing' if state is None else state.state}) — the item was "
            "rolled back; see the HA log for the validation error"
        )
    return item_id


async def async_delete_automation(hass: HomeAssistant, item_id: str) -> bool:
    """Remove one automation item; returns whether it existed.

    A targeted reload of the deleted id makes HA drop the entity; the item
    is gone from automations.yaml either way.
    """
    path = _automations_path(hass)
    async with _writer_lock(hass):
        items = await hass.async_add_executor_job(_read_items, path)
        kept = [i for i in items if str(i.get("id")) != item_id]
        if len(kept) == len(items):
            return False
        await hass.async_add_executor_job(_write_items, path, kept)
    await _async_reload(hass, item_id)
    return True


async def async_get_item(hass: HomeAssistant, item_id: str) -> dict[str, Any] | None:
    """The current stored config for one automation id (read via the executor)."""
    items = await hass.async_add_executor_job(_read_items, _automations_path(hass))
    for item in items:
        if str(item.get("id")) == item_id:
            return item
    return None


async def async_list_items(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Every stored YAML-file automation ([] when the file is absent).

    No writer lock: ``_write_items`` is an atomic rename, so a plain read
    always sees a whole file — the old one or the new one, never a torn one.
    """
    return await hass.async_add_executor_job(_read_items, _automations_path(hass))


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
