"""Recorder reads shared by the nightly pass and the activity feed (refactor 2.1).

Significant-state fetches, entity spec expansion and the activity-page
shape — the read side of history, with no LLM and no runtime state.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .activity import DEFAULT_LIMIT, dedupe_activity
from .errors import AnalysisUnavailableError
from .subscriptions import Subscriptions, registry_is_noise

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


_LOGGER = logging.getLogger(__name__)

# Injectable seam for tests: the nightly's history provider.
HistoryProvider = Callable[[], Awaitable[dict[str, list[tuple[datetime, str]]]]]


async def _fetch_significant_states(
    hass: HomeAssistant, entity_ids: list[str], start: datetime, *, noun: str, verb: str
) -> dict[str, Any]:
    """One batched significant-state query, shared by analysis and the feed.

    ``get_significant_states`` is the batch API (``state_changes_during_period``
    takes a single entity id): one query for the whole entity list, not one
    per entity — whole-domain subscriptions can mean hundreds of entities and
    hundreds of round-trips otherwise. Rows come back ascending (oldest
    first) and attribute-only changes are excluded. ``noun``/``verb`` phrase
    the user-facing errors for the caller ("history"/"analyse",
    "activity"/"show").
    """
    from homeassistant.components.recorder import (  # function-local: purity guard
        history,
    )

    if "recorder" not in hass.config.components:
        raise AnalysisUnavailableError(
            f"the recorder/history integration is not available, so PHIL9000 "
            f"has no {noun} to {verb}"
        )
    if not entity_ids:
        return {}
    try:
        return await hass.async_add_executor_job(
            history.get_significant_states,
            hass,
            start,
            None,
            entity_ids,
            None,  # filters
            False,  # include_start_time_state
            True,  # significant_changes_only (drops attribute-only rows)
            False,  # minimal_response
            True,  # no_attributes
        )
    except Exception as err:  # noqa: BLE001 — surface as a friendly error
        _LOGGER.warning("Could not read %s for PHIL9000", noun, exc_info=True)
        raise AnalysisUnavailableError(f"reading {noun} failed: {err}") from err


async def async_collect_history(
    hass: HomeAssistant, entity_ids: list[str], days: int
) -> dict[str, list[tuple[datetime, str]]]:
    """State-change history per entity, read from HA's recorder.

    One recorder query for the whole entity list (see
    :func:`_fetch_significant_states`).
    """
    start = datetime.now(UTC) - timedelta(days=days)
    changes = await _fetch_significant_states(
        hass, entity_ids, start, noun="history", verb="analyse"
    )
    events_by_entity: dict[str, list[tuple[datetime, str]]] = {}
    for entity_id in entity_ids:
        # minimal_response/compressed_state_format are off: rows are States.
        states = changes.get(entity_id, [])
        if states:
            events_by_entity[entity_id] = [
                (state.last_changed, state.state)  # type: ignore[union-attr]
                for state in states
            ]
    return events_by_entity


# Seven days back, capped at DEFAULT_LIMIT rows after filtering: with the
# noise rules in place a busy home rarely reaches 1000 real changes in a
# shorter window, so the cap — not the window — is the usual bound. The
# query is one indexed read (significant changes only, per metadata_id)
# when the panel opens; the row cap still bounds the websocket payload.
ACTIVITY_LOOKBACK_HOURS = 168


async def async_fetch_activity(
    hass: HomeAssistant, entity_ids: list[str], limit: int = DEFAULT_LIMIT
) -> list[dict[str, Any]]:
    """Newest real state changes on the observed entities (the panel feed).

    Reads the recorder — HA's single central activity log — in one query
    (see :func:`_fetch_significant_states`), marks attribute-only rows as
    non-changes, derives old_state from the previous recorded state, and
    merges through dedupe_activity (newest
    first, capped). The window is a week but the cap usually binds first
    (with availability/no-change rows filtered, even busy homes rarely
    produce 1000 real changes faster than that); the query stays a single
    indexed read, and the cap bounds the websocket payload.
    """
    start = datetime.now(UTC) - timedelta(hours=ACTIVITY_LOOKBACK_HOURS)
    changes = await _fetch_significant_states(hass, entity_ids, start, noun="activity", verb="show")
    rows: list[dict[str, Any]] = []
    for entity_id in entity_ids:
        # minimal_response/compressed_state_format are off: rows are States.
        states = changes.get(entity_id, [])
        for index, state in enumerate(states):
            older = states[index - 1] if index > 0 else None
            rows.append(
                {
                    "entity_id": entity_id,
                    "at": state.last_changed.astimezone(UTC).isoformat(),  # type: ignore[union-attr]
                    "old_state": older.state if older is not None else None,  # type: ignore[union-attr]
                    "new_state": state.state,  # type: ignore[union-attr]
                    # The query already excludes attribute-only rows.
                    "state_changed": True,
                }
            )
    return dedupe_activity(rows, limit)


def _expand_specs(hass: HomeAssistant, specs: list[str], exclude: list[str]) -> list[str]:
    """Resolve domain/entity-id subscriptions to concrete entity ids."""
    from homeassistant.helpers.entity_registry import (  # function-local: purity guard
        async_get as async_get_entity_registry,
    )

    is_noise = registry_is_noise(async_get_entity_registry(hass))
    return Subscriptions(specs, exclude).expand(hass.states.async_entity_ids(), is_noise)
