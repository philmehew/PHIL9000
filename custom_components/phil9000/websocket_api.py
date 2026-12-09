"""Websocket API: PHIL9000's data surface for the basic frontend.

Commands are registered once per HA run from the integration's async_setup;
handlers resolve the current runtime from hass.data on every message, so
config-entry reloads are transparent to connected clients. Since refactor
2.3 the recording and native-automation families live in ``ws_recording``
and ``ws_native``; the shared preamble helpers (``_require``,
``_entry_or_error``, ``_send_native_gate_error``) stay here and the family
modules register themselves from ``async_setup``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import analysis
from .activity import DEFAULT_LIMIT, eligible_ring_rows, merge_event_history
from .analyser import DEFAULT_LOOKBACK_DAYS
from .authoring import AUTHORED_FALLBACK
from .automation_presentation import summarise_automation
from .automation_writer import (
    automation_state,
)
from .const import (
    ATTR_BEHAVIOUR_ID,
    BEHAVIOURS_FILE,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONFIG_DIR,
    DOMAIN,
    NAME_LIMIT,
    NO_ACTIONS_NOTE,
    NOT_LOADED,
    NOTES_LIMIT,
    OBSERVABLE_DOMAINS,
    OPTION_ANALYSIS_DAYS,
    PREVIEW_LINES,
    domain_label_parts,
)
from .learned import LearnedCreateError
from .models import Behaviour, BehaviourStatus
from .subscriptions import is_valid_entity_id
from .yaml_store import dump_yaml_string

if TYPE_CHECKING:
    from homeassistant.components.websocket_api import ActiveConnection
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)


def current_runtime(hass: HomeAssistant) -> Phil9000Runtime | None:
    """The runtime of the (single) loaded PHIL9000 config entry, if any."""
    for runtime in hass.data.get(DOMAIN, {}).values():
        return runtime
    return None


def _event_feed(runtime: Phil9000Runtime) -> list[dict[str, Any]]:
    """Ring rows eligible for the feed: still observed, inside the window.

    Filtered at read time, not write time, so muting a chatty event entity
    (a Frigate camera's motion events, say) also hides the history it left
    behind, exactly like a muted state entity. The filter itself is shared
    with the analysis digest (activity.eligible_ring_rows) — two copies of
    "eligible ring rows" had already drifted.
    """
    from datetime import UTC, datetime, timedelta  # function-local: purity guard

    cutoff = datetime.now(UTC) - timedelta(hours=analysis.ACTIVITY_LOOKBACK_HOURS)
    return eligible_ring_rows(
        runtime.event_rows,
        since=cutoff,
        matches=lambda entity_id: runtime.subscriptions.matches(entity_id, runtime.is_noise),
    )


def _subscribe_live(
    subscribers: list[Callable[[dict], None]], connection: ActiveConnection, msg_id: int
) -> None:
    """Shared bookkeeping for the three live feeds.

    Answer the subscribe, append one push callback to the runtime's
    subscriber list, and remove it when the connection closes. Distinct
    from the declined _entry_or_error item (reviews #2/#5): the _require
    guard STAYS inline in every handler — only the identical push/
    unsubscribe tail lives here.
    """
    from homeassistant.components import (  # module-level handlers can't see
        websocket_api,  # async_setup's local import (same reason as F7 helper)
    )

    connection.send_result(msg_id)

    def push(payload: dict) -> None:
        connection.send_message(websocket_api.event_message(msg_id, payload))

    def unsubscribe() -> None:
        if push in subscribers:
            subscribers.remove(push)

    subscribers.append(push)
    connection.subscriptions[msg_id] = unsubscribe


def _preview(behaviour: Behaviour) -> dict[str, Any]:
    """What Create automation would build — the unified proposal payload (D12).

    Candidates are created *from their stored draft* and nothing else: the
    authoring switch (✨ Propose / Build from what I have) is the single author,
    so the card previews exactly the config Create will write, in the same shape
    a recorded proposal shows (summary lines plus the YAML Home Assistant will
    run). A candidate with no draft yet — the normal pre-Propose state, or a
    hand-written row — says so in place of the Create button.
    """

    if not behaviour.draft:
        return {
            "preview": None,
            "preview_error": "No automation drafted yet — press ✨ Propose to draft one "
            "with the model, or Build from what I have to compile it from the pattern.",
        }
    # A pattern with no actions compiles to the placeholder notification
    # (pattern_native); re-surface the "press Refine" hint the compiler notes
    # carry, derived here so the draft stays just the config.
    notes = [NO_ACTIONS_NOTE] if not behaviour.actions else []
    # The loud deterministic fallback (E3): when an LLM pass was asked for and
    # refused, the draft is the pattern's own build — the user must see that,
    # not silently get less than they chose.
    if behaviour.draft_authored_by == AUTHORED_FALLBACK:
        notes = [
            "the model's proposal was refused — built from the pattern directly; "
            "press ✨ again to try the model, or Refine to adjust it"
        ] + notes
    return {
        "preview": summarise_automation(behaviour.draft)[:PREVIEW_LINES],
        "preview_notes": notes,
        "preview_yaml": dump_yaml_string(behaviour.draft),
    }


def _send_native_gate_error(connection: ActiveConnection, msg_id: int, err: Exception) -> None:
    """The create-gate error routing (one mapping).

    LearnedCreateError → ERR_NOT_SUPPORTED (compilation / policy refusal).
    Anything else (ValueError from require_behaviour) → ERR_NOT_FOUND.
    Shared between set_status and learned_create so the two handlers
    cannot drift again.
    """
    from homeassistant.components.websocket_api import (  # module-level handlers
        ERR_NOT_FOUND,  # can't see async_setup's local import
        ERR_NOT_SUPPORTED,
    )

    # A gate refusal leaves no other trace (no analysis-log entry, no Home
    # Assistant error), so log it here — otherwise a silenced panel would be
    # the only record that it was refused at all.
    _LOGGER.info("PHIL9000 refusal: %s", err)
    if isinstance(err, LearnedCreateError):
        connection.send_error(msg_id, ERR_NOT_SUPPORTED, str(err))
    else:
        connection.send_error(msg_id, ERR_NOT_FOUND, str(err))


def _entry(hass: HomeAssistant):  # noqa: ANN202 — ConfigEntry (HA type, purity guard)
    """The (single) PHIL9000 config entry, or None."""
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0] if entries else None


def _entry_or_error(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]):  # noqa: ANN202 — ConfigEntry | None (HA type, purity guard)
    """The config entry, having answered NOT_FOUND when there is none.

    The runtime's presence practically guarantees an entry (setup creates
    it, unload tears the runtime down), but every analysis signature takes
    a ConfigEntry, so the None case is answered rather than assumed.
    """
    entry = _entry(hass)
    if entry is None:
        from homeassistant.components.websocket_api import (  # function-local: purity guard
            ERR_NOT_FOUND,
        )

        # One phrasing for "the integration is not there to serve this",
        # shared with _require and the service handlers.
        connection.send_error(msg["id"], ERR_NOT_FOUND, NOT_LOADED)
    return entry


def _require(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
    *,
    admin: bool = False,
) -> Phil9000Runtime | None:
    """The runtime for this message, or None after sending the right error.

    ``admin`` gates commands that amend settings: confirmed behaviours
    run service calls with the integration's authority, so only admin
    users may define or trigger them. Shared with the ws_recording and
    ws_native families, hence module level with a
    function-local HA import.
    """
    from homeassistant.components.websocket_api import (  # function-local: purity guard
        ERR_NOT_FOUND,
        ERR_UNAUTHORIZED,
    )

    runtime = current_runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], ERR_NOT_FOUND, NOT_LOADED)
        return None
    if admin and (connection.user is None or not connection.user.is_admin):
        connection.send_error(msg["id"], ERR_UNAUTHORIZED, "PHIL9000 requires an admin user")
        return None
    return runtime


async def _async_apply_entry_data(hass: HomeAssistant, entry: Any, data: dict[str, Any]) -> None:  # noqa: ANN001 — ConfigEntry (HA type, purity guard)
    """Persist changed entry data and apply it before the caller answers.

    The update listener swaps the subscriptions; blocking until done means
    the very next event already honours the change.
    """
    if data != dict(entry.data):
        hass.config_entries.async_update_entry(entry, data=data)
        await hass.async_block_till_done()


def async_setup(hass: HomeAssistant) -> None:
    """Register the phil9000 websocket commands (idempotent per HA run)."""
    import voluptuous as vol  # function-local: purity guard
    from homeassistant.components import (  # function-local: purity guard
        websocket_api,
    )

    @websocket_api.websocket_command({"type": "phil9000/behaviours"})
    @websocket_api.async_response
    async def handle_behaviours(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        if (runtime := _require(hass, connection, msg)) is None:
            return
        entry = _entry(hass)
        window_days = (
            int(entry.options.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS))
            if entry is not None
            else DEFAULT_LOOKBACK_DAYS
        )
        connection.send_result(
            msg["id"],
            {
                "path": hass.config.path(CONFIG_DIR, BEHAVIOURS_FILE),
                "observed_entities": runtime.observed_entities(hass),
                # The authoring switch: the learned cards show ✨ Propose only
                # when a model route exists (deterministic is always available).
                "llm_available": runtime.llm_available,
                # The audit window, so a candidate's "seen N times" reads
                # "...in the last M days" honestly.
                "window_days": window_days,
                "behaviours": [
                    {
                        **behaviour.to_dict(),
                        **_preview(behaviour),
                    }
                    for behaviour in runtime.behaviours.values()
                ],
                "native_automations": [
                    {
                        "id": record.id,
                        "name": record.name,
                        "description": record.description,
                        "created_at": record.created_at,
                        "hits": record.hits,
                        "source": record.source,
                        "feedback": record.feedback,
                        # or {} per the sibling-guard rule:
                        # demo is always a dict today, keep it required-safe.
                        "origin": (
                            record.demo_dict.get("occurrences_at_creation")
                            if record.demo_dict.get("kind") == "pattern"
                            else None
                        ),
                        **automation_state(hass, record.id),
                    }
                    for record in runtime.native_automations
                ],
            },
        )

    @websocket_api.websocket_command(
        {
            "type": "phil9000/set_status",
            vol.Required(ATTR_BEHAVIOUR_ID): str,
            vol.Required("status"): vol.In([status.value for status in BehaviourStatus]),
        }
    )
    @websocket_api.async_response
    async def handle_set_status(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        try:
            await runtime.async_set_status(
                hass, msg[ATTR_BEHAVIOUR_ID], BehaviourStatus(msg["status"])
            )
        except (LearnedCreateError, ValueError) as err:
            _send_native_gate_error(connection, msg["id"], err)
            return
        connection.send_result(msg["id"])

    @websocket_api.websocket_command({"type": "phil9000/delete_behaviour", "behaviour_id": str})
    @websocket_api.async_response
    async def handle_delete_behaviour(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Remove a behaviour permanently (runtime + store) — a real delete.

        Dismiss keeps a row listed (the nightly's "stop learning this");
        this is the button for "make it gone".
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if runtime.behaviours.get(msg["behaviour_id"]) is None:
            connection.send_error(
                msg["id"],
                websocket_api.ERR_NOT_FOUND,
                f"no behaviour {msg['behaviour_id']} to delete",
            )
            return
        runtime.behaviours.pop(msg["behaviour_id"], None)
        await runtime.async_persist_behaviours(hass)
        connection.send_result(msg["id"])

    @websocket_api.websocket_command(
        {
            "type": "phil9000/activity",
            vol.Optional("limit", default=DEFAULT_LIMIT): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=2000)
            ),
        }
    )
    @websocket_api.async_response
    async def handle_activity(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        runtime = _require(hass, connection, msg)
        if runtime is None:
            return
        entities = runtime.observed_entities(hass)
        # Diagnostics the panel shows under the heading: when the feed looks
        # wrong, "N rows / M entities / K h window" answers server-vs-config
        # questions without reading logs.
        info = {
            "observed": len(entities),
            "window_hours": analysis.ACTIVITY_LOOKBACK_HOURS,
            "limit": msg["limit"],
            # A short list is usually the real answer, so send it when small.
            "observed_entities": entities if len(entities) <= 10 else None,
        }
        events = _event_feed(runtime)
        hint = None
        try:
            items = await analysis.async_fetch_activity(hass, entities, msg["limit"])
        except analysis.AnalysisUnavailableError as err:
            # Empty feed plus a hint (no recorder, or the entities are excluded
            # from it) is more useful to the panel than a hard error — but
            # presses from the ring are still real history worth showing.
            items = []
            hint = str(err)
        merged = merge_event_history(items, events, msg["limit"])
        result: dict[str, Any] = {"items": merged, **info}
        if hint is not None and merged:
            result["hint"] = f"{hint} (button presses below come from PHIL9000's own log)"
        elif hint is not None:
            result["hint"] = hint
        connection.send_result(msg["id"], result)

    @websocket_api.websocket_command({"type": "phil9000/subscribe_activity"})
    @websocket_api.async_response
    async def handle_subscribe_activity(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Live activity feed: one message per observed state change."""
        if (runtime := _require(hass, connection, msg)) is None:
            return
        _subscribe_live(runtime.activity_subscribers, connection, msg["id"])

    @websocket_api.websocket_command({"type": "phil9000/analysis_log"})
    @websocket_api.async_response
    async def handle_analysis_log(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Recent LLM analysis runs, newest first (the panel's Analysis log).

        ``running`` tells the panel whether a run is in flight right now (e.g.
        started from another tab, the service or the nightly job), so it can
        show its "Analysis running…" status on open.
        """
        if (runtime := _require(hass, connection, msg)) is None:
            return
        connection.send_result(
            msg["id"],
            {"entries": list(reversed(runtime.analysis_log)), "running": runtime.analysis_running},
        )

    @websocket_api.websocket_command({"type": "phil9000/subscribe_analysis_log"})
    @websocket_api.async_response
    async def handle_subscribe_analysis_log(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Live analysis log: one message per run event (start, progress, result)."""
        if (runtime := _require(hass, connection, msg)) is None:
            return
        _subscribe_live(runtime.analysis_log_subscribers, connection, msg["id"])

    @websocket_api.websocket_command({"type": "phil9000/run_analysis"})
    @websocket_api.async_response
    async def handle_run_analysis(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        try:
            summary = await analysis.async_run_analysis(hass, entry, runtime, trigger="manual")
        except analysis.AnalysisUnavailableError as err:
            # Friendly expected failures: no recorder/agent, agent error, busy.
            connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
            return
        connection.send_result(msg["id"], summary)

    @websocket_api.websocket_command(
        {
            "type": "phil9000/set_name",
            vol.Required(ATTR_BEHAVIOUR_ID): str,
            vol.Required("name"): vol.All(str, vol.Length(min=1, max=NAME_LIMIT)),
        }
    )
    @websocket_api.async_response
    async def handle_set_name(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        try:
            await runtime.async_rename(hass, msg[ATTR_BEHAVIOUR_ID], msg["name"].strip())
        except ValueError as err:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, str(err))
            return
        connection.send_result(msg["id"])

    @websocket_api.websocket_command(
        {
            "type": "phil9000/set_notes",
            vol.Required(ATTR_BEHAVIOUR_ID): str,
            vol.Required("notes"): vol.All(str, vol.Length(max=NOTES_LIMIT)),
        }
    )
    @websocket_api.async_response
    async def handle_set_notes(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Save the user's notes on a learned pattern before proposing it.

        The learned counterpart of the recording notes box: text the authoring
        model is told alongside the pattern (plan E4). Persisted on the
        candidate's row so it survives a reload and rides into every Propose from then on.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        behaviour = runtime.behaviours.get(msg[ATTR_BEHAVIOUR_ID])
        if behaviour is None:
            connection.send_error(
                msg["id"], websocket_api.ERR_NOT_FOUND, f"no behaviour {msg[ATTR_BEHAVIOUR_ID]}"
            )
            return
        behaviour.notes = msg["notes"].strip()
        await runtime.async_persist_behaviours(hass)
        connection.send_result(msg["id"])

    @websocket_api.websocket_command({"type": "phil9000/monitoring"})
    @websocket_api.async_response
    async def handle_monitoring(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """What the entry observes: domain specs, extra entities, mutes."""
        if (runtime := _require(hass, connection, msg)) is None:
            return
        subscriptions = runtime.subscriptions
        domain_options = []
        for domain in sorted(OBSERVABLE_DOMAINS):
            label, hint = domain_label_parts(domain)
            domain_options.append({"value": domain, "label": label, "hint": hint})
        connection.send_result(
            msg["id"],
            {
                "domains": sorted(subscriptions.domains),
                "domain_options": domain_options,
                "entities": sorted(subscriptions.entity_ids),
                "muted": sorted(subscriptions.excluded),
                "observed": runtime.observed_entities(hass),
            },
        )

    @websocket_api.websocket_command(
        {"type": "phil9000/mute_entity", vol.Required("entity_id"): str}
    )
    @websocket_api.async_response
    async def handle_mute_entity(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Stop observing an entity (persisted in the entry's exclude list).

        The update listener swaps the runtime subscriptions in place, so the
        mute applies to the next state change and live panel feeds keep
        working — no entry reload.
        """
        await _async_set_mute(hass, connection, msg, mute=True)

    @websocket_api.websocket_command(
        {"type": "phil9000/unmute_entity", vol.Required("entity_id"): str}
    )
    @websocket_api.async_response
    async def handle_unmute_entity(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Resume observing a previously muted entity."""
        await _async_set_mute(hass, connection, msg, mute=False)

    async def _async_set_mute(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any], *, mute: bool
    ) -> None:
        if _require(hass, connection, msg, admin=True) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        entity_id = msg["entity_id"].strip().lower()
        if not is_valid_entity_id(entity_id):
            connection.send_error(
                msg["id"], websocket_api.ERR_INVALID_FORMAT, f"{entity_id!r} is not an entity id"
            )
            return
        excluded = set(entry.data.get(CONF_EXCLUDE_ENTITIES, ()))
        if mute:
            excluded.add(entity_id)
        else:
            excluded.discard(entity_id)
        data = dict(entry.data)
        if excluded:
            data[CONF_EXCLUDE_ENTITIES] = sorted(excluded)
        else:
            data.pop(CONF_EXCLUDE_ENTITIES, None)
        await _async_apply_entry_data(hass, entry, data)
        connection.send_result(msg["id"], {"muted": sorted(excluded)})

    @websocket_api.websocket_command(
        {
            "type": "phil9000/set_observed",
            vol.Required("entity_id"): str,
            vol.Required("observed"): bool,
        }
    )
    @websocket_api.async_response
    async def handle_set_observed(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Tick-box semantics for the panel's entity browser.

        observed=True  → unmute, and make sure the entity is covered (added as
                         an explicit spec when its domain isn't subscribed).
        observed=False → if currently observed: drop any explicit spec and
                         mute it (domain coverage alone would keep it live).
        Anything not observed stays untouched (no phantom mutes).
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        entity_id = msg["entity_id"].strip().lower()
        if not is_valid_entity_id(entity_id):
            connection.send_error(
                msg["id"], websocket_api.ERR_INVALID_FORMAT, f"{entity_id!r} is not an entity id"
            )
            return
        specs = set(entry.data.get(CONF_ENTITIES, ()))
        excluded = set(entry.data.get(CONF_EXCLUDE_ENTITIES, ()))
        if msg["observed"]:
            excluded.discard(entity_id)
            if entity_id not in specs and entity_id.partition(".")[0] not in specs:
                specs.add(entity_id)
        elif runtime.subscriptions.matches(entity_id, runtime.is_noise):
            specs.discard(entity_id)
            excluded.add(entity_id)
        data = {**entry.data, CONF_ENTITIES: sorted(specs)}
        if excluded:
            data[CONF_EXCLUDE_ENTITIES] = sorted(excluded)
        else:
            data.pop(CONF_EXCLUDE_ENTITIES, None)
        await _async_apply_entry_data(hass, entry, data)
        connection.send_result(
            msg["id"],
            {"muted": sorted(excluded), "explicit": sorted(s for s in specs if "." in s)},
        )

    @websocket_api.websocket_command(
        {"type": "phil9000/set_domains", vol.Required("domains"): [str]}
    )
    @websocket_api.async_response
    async def handle_set_domains(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Replace the subscribed domains (the panel's domain checklist).

        Explicit entity ids added from the panel survive untouched, as do the
        exclusions; only the bare-domain specs are replaced. Applies in place.
        """
        if _require(hass, connection, msg, admin=True) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        wanted = {domain.strip().lower() for domain in msg["domains"]}
        unknown = sorted(wanted - OBSERVABLE_DOMAINS)
        if unknown:
            connection.send_error(
                msg["id"],
                websocket_api.ERR_INVALID_FORMAT,
                f"not observable domains: {', '.join(unknown)}",
            )
            return
        specs = {s for s in entry.data.get(CONF_ENTITIES, ()) if "." in s} | wanted
        data = {**entry.data, CONF_ENTITIES: sorted(specs)}
        await _async_apply_entry_data(hass, entry, data)
        connection.send_result(msg["id"], {"domains": sorted(wanted)})

    @websocket_api.websocket_command({"type": "phil9000/subscribe_recording"})
    @websocket_api.async_response
    async def handle_subscribe_recording(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Live recording session: one full snapshot per change."""
        if (runtime := _require(hass, connection, msg)) is None:
            return
        _subscribe_live(runtime.recording_subscribers, connection, msg["id"])

    for handler in (
        handle_behaviours,
        handle_set_status,
        handle_delete_behaviour,
        handle_activity,
        handle_subscribe_activity,
        handle_analysis_log,
        handle_subscribe_analysis_log,
        handle_run_analysis,
        handle_set_name,
        handle_set_notes,
        handle_monitoring,
        handle_mute_entity,
        handle_unmute_entity,
        handle_set_observed,
        handle_set_domains,
        handle_subscribe_recording,
    ):
        websocket_api.async_register_command(hass, handler)

    # The family splits. Function-local on purpose: the family
    # modules import the shared helpers (_require, _entry_or_error,
    # _send_native_gate_error) from this module, so a module-level import
    # here would be a cycle.
    from .ws_native import async_register as _register_native
    from .ws_recording import async_register as _register_recording

    _register_native(hass)
    _register_recording(hass)
