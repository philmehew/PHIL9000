"""Confirming a learned pattern: compile, validate, create in Home Assistant.

Phase 3 of the native-automation migration: a candidate the user accepts
becomes a real automation through the same gates as a recorded proposal —
deterministic compile (pattern_native), the household whitelist validator,
HA's own validator, the writer — and takes its place in the registry as a
``NativeAutomationRecord`` with its origin recorded in ``source``. The
evidence that justified it (the pattern, its signature, what it had been
seen doing) is stored in ``demo``, the twin of the teaching evidence a
recorded row carries, so the nightly can keep treating created automations
as known and never re-propose them.

Shared by the panel's Create button and the confirm service: one gate, one
plumbing path, whichever way the user opens it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .analyser import behaviour_signature
from .automation_validate import validate_native_automation
from .automation_writer import async_set_automation
from .models import Behaviour, NativeAutomationRecord
from .pattern_native import compile_behaviour
from .recording import BEHAVIOUR_ID_PREFIX, summarise_automation

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)


class LearnedCreateError(ValueError):
    """The pattern could not be compiled or its automation refused.

    Distinct from ``require_behaviour``'s unknown-id ValueError so callers
    can tell "no such candidate" from "this candidate cannot become an
    automation" — the message is user-presentable either way.
    """


async def async_create_from_behaviour(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    behaviour: Behaviour,
    *,
    name: str | None = None,
    source: str | None = None,
    created_at: str | None = None,
) -> NativeAutomationRecord:
    """Create the native automation for one engine behaviour.

    Raises ``LearnedCreateError`` with a user-presentable reason when the
    pattern cannot be compiled or the compiled automation fails validation —
    no HA write has happened at that point, and the behaviour stays
    untouched. ``name`` (typed by the user) beats the stored name. Origin:
    ``source``/``created_at`` are explicit for the Phase 4 conversion pass
    (``converted``, row created when the behaviour was); the user-facing
    paths derive it — legacy recorded rows (``rec-`` ids) keep provenance
    ``recorded``, nightly candidates become ``learned``.
    """
    try:
        compiled = compile_behaviour(behaviour)
    except ValueError as err:
        raise LearnedCreateError(str(err)) from err
    allowed = set(runtime.subscriptions.expand(hass.states.async_entity_ids(), runtime.is_noise))
    # User-defined action targets are trusted (they are not the LLM's doing);
    # the pattern's own entities must still be observed.
    allowed.update(action.entity_id for action in behaviour.actions if action.entity_id)
    report = validate_native_automation(
        compiled.config,
        allowed_entities=allowed,
        service_exists=lambda domain, service: hass.services.has_service(domain, service),
    )
    if not report.ok:
        raise LearnedCreateError(
            "the compiled automation was refused: " + "; ".join(report.errors[:3])
        )

    display_name = (name or behaviour.name).strip()[:120] or "Learned routine"
    description = (
        behaviour.description.strip() or "; ".join(summarise_automation(report.config))[:500]
    )
    alias = display_name if display_name.startswith("P9000 - ") else f"P9000 - {display_name}"
    item: dict[str, Any] = {"id": behaviour.id, "alias": alias, **report.config}
    if description:
        item["description"] = description
    await async_set_automation(hass, item)

    demo: dict[str, Any] = {
        "kind": "pattern",
        "pattern": behaviour.to_dict(),
        "signature": behaviour_signature(behaviour),
        "entities": sorted(
            {step.entity_id for step in behaviour.steps}
            | {action.entity_id for action in behaviour.actions if action.entity_id}
        ),
        "occurrences_at_creation": behaviour.occurrences,
    }
    record = NativeAutomationRecord(
        id=behaviour.id,
        name=display_name,
        description=description,
        config=item,
        demo=demo,
        created_at=created_at or datetime.now(UTC).isoformat(),
        hits=0,
        source=source
        or ("recorded" if behaviour.id.startswith(BEHAVIOUR_ID_PREFIX) else "learned"),
    )
    await runtime.async_upsert_native(hass, record)
    # The engine stops watching what Home Assistant now runs.
    runtime.engine.remove_behaviour(behaviour.id)
    await hass.async_add_executor_job(runtime.store.save, list(runtime.engine.behaviours.values()))
    _LOGGER.info(
        "Created native automation %r (%s) from behaviour %s",
        display_name,
        behaviour.id,
        behaviour.status.value,
    )
    return record
