"""Confirming a learned pattern: compile, validate, create in Home Assistant.

Native-automation migration: a candidate the user accepts
becomes a real automation through the same gates as a recorded proposal —
deterministic compile (pattern_native), the household whitelist validator,
HA's own validator, the writer — and takes its place in the registry as a
``NativeAutomationRecord`` with its origin recorded in ``source``. The
evidence that justified it (the pattern, its signature, what it had been
seen doing) is stored in ``demo``, the twin of the teaching evidence a
recorded automation carries, so the nightly can keep treating created automations
as known and never re-propose them.

Shared by the panel's Create button and the confirm service: one gate, one
plumbing path, whichever way the user opens it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .analyser import behaviour_signature
from .automation_presentation import summarise_automation
from .automation_validate import (
    build_allowed_entities,
    ha_service_exists,
    report_tolerates_placeholder,
    validate_native_automation,
)
from .const import truncate_description, truncate_name
from .models import Behaviour, BehaviourStatus, NativeAutomationRecord
from .pattern_native import compile_behaviour
from .recording import BEHAVIOUR_ID_PREFIX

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


def prefix_alias(name: str) -> str:
    """The HA alias carrying the visible PHIL9000 prefix (never doubled)."""
    return name if name.startswith("P9000 - ") else f"P9000 - {name}"


def allowed_entities_for(
    hass: HomeAssistant, runtime: Phil9000Runtime, behaviour: Behaviour
) -> set[str]:
    """The one whitelist a pattern's automation is checked against.

    Observed household entities, plus the pattern's own step entities — it
    was learned from them, so they stay legitimate even when HA has not
    republished their states since a restart — plus the user-defined action
    targets, which are the user's doing rather than the model's. Every gate
    (nightly authoring, on-demand Propose, Create) must use this ONE set,
    or a candidate authors fine nightly and then refuses at Create. The
    union rule itself is build_allowed_entities: every other
    origin builds its whitelist through it the same way.
    """
    return build_allowed_entities(
        runtime.observed_entities(hass),
        (step.entity_id for step in behaviour.steps),
        (action.entity_id for action in behaviour.actions if action.entity_id),
    )


def build_behaviour_draft(
    behaviour: Behaviour,
    *,
    allowed_entities: set[str],
    service_exists: Any,  # Callable[[str, str], bool]
    press_triggers: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile one pattern and validate it into an automation draft.

    The one authoring path for drafts (unified pipeline D12): the nightly
    runs it before a proposal or refinement reaches the panel and stores the
    result on the row, so the card previews, and Create builds, exactly this
    config. Raises ``LearnedCreateError`` — user-presentable — when the
    pattern cannot compile or the draft would be refused.

    One exception: a not-installed placeholder notification service is not a
    defect of the pattern — the placeholder is what stands in until the user
    refines in real actions. The create gate re-validates everything, so a
    household that truly lacks the service still refuses at Create.
    """
    try:
        compiled = compile_behaviour(behaviour, press_triggers=press_triggers)
    except ValueError as err:
        raise LearnedCreateError(str(err)) from err
    # User-defined action targets are trusted (not the LLM's doing); the
    # pattern's own entities must be in the caller's allowed set — pass
    # allowed_entities_for() to get exactly the gate whitelist.
    allowed = set(allowed_entities)
    allowed.update(action.entity_id for action in behaviour.actions if action.entity_id)
    report = validate_native_automation(
        compiled.config,
        allowed_entities=allowed,
        service_exists=service_exists,
    )
    if not report.ok and report_tolerates_placeholder(report):
        # The validator's normalised config, so the tolerated draft matches
        # what the passing path (and the create gate) would produce.
        return report.config
    if not report.ok:
        raise LearnedCreateError("; ".join(report.errors[:3]))
    return report.config


def _draft_for_create(
    hass: HomeAssistant, runtime: Phil9000Runtime, behaviour: Behaviour
) -> dict[str, Any]:
    """The config Create writes: the candidate's stored draft, always.

    There is no compile-on-demand path for candidates (user decision
    2026-11-29): the nightly draft gate is the single author, so a candidate
    without a draft is an inconsistency (or a hand-written row) and refuses
    with instructions instead of inventing a config the user never reviewed.

    Legacy CONFIRMED rows — the retry button's targets — predate drafts by
    definition, so the gate builds one in-pass, against the same live
    whitelist Create enforces.
    """
    if behaviour.draft:
        return behaviour.draft
    if behaviour.status is not BehaviourStatus.CONFIRMED:
        raise LearnedCreateError(
            "this candidate has no proposal draft yet — press ✨ Propose "
            "(or Build from what I have) to author one; Create appears once a "
            "draft exists"
        )
    # Strictly OBSERVED here, deliberately: this retry path compiles
    # without a user reviewing a draft, so an entity that no longer exists at
    # all (a deleted sensor) must refuse the row — unlike the draft/Create
    # gates, which share allowed_entities_for() so a reviewed draft never
    # dies at Create over an entity that has merely not republished yet.
    allowed = set(runtime.observed_entities(hass))
    return build_behaviour_draft(
        behaviour,
        allowed_entities=allowed,
        service_exists=ha_service_exists(hass),
        press_triggers=runtime.press_triggers,
    )


async def async_commit_automation(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    *,
    automation_id: str,
    name: str,
    description: str,
    config: dict[str, Any],
    demo: dict[str, Any],
    source: str,
    created_at: str | None,
    hits: int,
) -> NativeAutomationRecord:
    """Write one validated automation to HA and store its registry row.

    The shared tail of every create path — recorded (``record_save``),
    learned (``async_create_from_behaviour``) and the legacy-row retry that
    route through it: the P9000 alias, the item in HA's config collection,
    the registry row. Both flows run their validators BEFORE this call, so
    what lands here is already-checked config; nothing here re-judges it.
    """
    from .automation_writer import async_set_automation  # function-local: purity guard

    alias = prefix_alias(name)
    item: dict[str, Any] = {"id": automation_id, "alias": alias, **config}
    if description:
        item["description"] = description
    await async_set_automation(hass, item)
    record = NativeAutomationRecord(
        id=automation_id,
        name=name,
        description=description,
        demo=demo,
        created_at=created_at,
        hits=hits,
        source=source,
    )
    await runtime.async_upsert_native(hass, record)
    return record


async def async_create_from_behaviour(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    behaviour: Behaviour,
    *,
    name: str | None = None,
    source: str | None = None,
    created_at: str | None = None,
) -> NativeAutomationRecord:
    """Create the native automation for one candidate.

    Creates the candidate's stored draft (D12 — the exact config the card
    previewed); legacy CONFIRMED rows get one built in-pass (see
    ``_draft_for_create``). The create gate re-validates whatever config it
    got: the whitelist is computed here, against the live state machine.

    Raises ``LearnedCreateError`` with a user-presentable reason when there
    is no draft (and none can be built) or the config fails validation — no
    HA write has happened at that point, and the behaviour stays untouched.
    ``name`` (typed by the user) beats the stored name. Origin derives
    itself: legacy recorded automations (``rec-`` ids) keep provenance
    ``recorded``, nightly candidates become ``learned``; ``converted`` rows
    were tagged by the startup conversion pass that retired in v0.19.0.
    """
    base = _draft_for_create(hass, runtime, behaviour)
    allowed = allowed_entities_for(hass, runtime, behaviour)
    report = validate_native_automation(
        base,
        allowed_entities=allowed,
        service_exists=ha_service_exists(hass),
    )
    if not report.ok:
        raise LearnedCreateError(
            "the compiled automation was refused: " + "; ".join(report.errors[:3])
        )

    display_name = truncate_name(name or behaviour.name) or "Learned routine"
    description = behaviour.description.strip() or truncate_description(
        "; ".join(summarise_automation(report.config))
    )
    # The draft did its job — the live automation config in the registry row
    # is the truth from here; the stored evidence stays the plain pattern.
    behaviour.draft = None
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
    record = await async_commit_automation(
        hass,
        runtime,
        automation_id=behaviour.id,
        name=display_name,
        description=description,
        config=report.config,
        demo=demo,
        source=source
        or ("recorded" if behaviour.id.startswith(BEHAVIOUR_ID_PREFIX) else "learned"),
        created_at=created_at or datetime.now(UTC).isoformat(),
        hits=0,
    )
    # The nightly no longer watches what Home Assistant now runs.
    runtime.behaviours.pop(behaviour.id, None)
    await runtime.async_persist_behaviours(hass)
    _LOGGER.info(
        "Created native automation %r (%s) from behaviour %s",
        display_name,
        behaviour.id,
        behaviour.status.value,
    )
    return record
