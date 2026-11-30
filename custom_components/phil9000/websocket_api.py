"""Websocket API: PHIL9000's data surface for the basic frontend (Milestone 4).

Commands are registered once per HA run from the integration's async_setup;
handlers resolve the current runtime from hass.data on every message, so
config-entry reloads are transparent to connected clients.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from . import analysis
from .activity import DEFAULT_LIMIT, merge_event_history
from .analyser import DEFAULT_LOOKBACK_DAYS
from .authoring import AUTHORED_FALLBACK
from .automation_validate import build_allowed_entities, ha_service_exists
from .automation_writer import (
    automation_state,
)
from .const import (
    ATTR_BEHAVIOUR_ID,
    BEHAVIOURS_FILE,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONFIG_DIR,
    DESCRIPTION_LIMIT,
    DOMAIN,
    NAME_LIMIT,
    NO_ACTIONS_NOTE,
    NOT_LOADED,
    OBSERVABLE_DOMAINS,
    OPTION_ANALYSIS_DAYS,
    RECORDED_ROUTINE_FALLBACK,
    SUMMARY_FALLBACK_LIMIT,
    domain_label_parts,
    truncate_description,
    truncate_name,
)
from .learned import LearnedCreateError
from .models import Behaviour, BehaviourStatus, ensure_utc
from .recording import (
    BEHAVIOUR_ID_PREFIX,
    direct_native_automation,
    suggest_native_name,
    summarise_automation,
)
from .subscriptions import is_valid_entity_id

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
    behind, exactly like a muted state entity.
    """
    from datetime import UTC, datetime, timedelta  # function-local: purity guard

    cutoff = datetime.now(UTC) - timedelta(hours=analysis.ACTIVITY_LOOKBACK_HOURS)
    rows: list[dict[str, Any]] = []
    for row in runtime.event_rows:
        entity_id = row.get("entity_id")
        if not isinstance(entity_id, str):
            continue
        if not runtime.subscriptions.matches(entity_id, runtime.is_noise):
            continue
        try:
            # ensure_utc: a hand-edited events_ring.yaml may carry naive
            # timestamps — treat them as UTC rather than let an aware-vs-naive
            # comparison raise TypeError and kill the handler.
            if ensure_utc(datetime.fromisoformat(str(row.get("at")))) < cutoff:
                continue
        except (ValueError, TypeError):
            continue
        rows.append(row)
    return rows


def _preview(behaviour: Behaviour) -> dict[str, Any]:
    """What Create automation would build — the unified proposal payload (D12).

    Candidates are created *from their stored draft* and nothing else: the
    authoring switch (✨ Propose / Build from what I have) is the single author,
    so the card previews exactly the config Create will write, in the same shape
    a recorded proposal shows (summary lines plus the YAML Home Assistant will
    run). A candidate with no draft yet — the normal pre-Propose state, or a
    hand-written row — says so in place of the Create button.
    """
    import yaml  # function-local: purity guard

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
        "preview": summarise_automation(behaviour.draft)[:6],
        "preview_notes": notes,
        "preview_yaml": yaml.safe_dump(behaviour.draft, allow_unicode=True, sort_keys=False),
    }


def _send_native_gate_error(connection: ActiveConnection, msg_id: int, err: Exception) -> None:
    """The create-gate error routing (one mapping, review #7 rule 4).

    LearnedCreateError → ERR_NOT_SUPPORTED (compilation / policy refusal).
    Anything else (ValueError from require_behaviour) → ERR_NOT_FOUND.
    Shared between set_status and learned_create so the two handlers
    cannot drift again.
    """
    from homeassistant.components.websocket_api import (  # module-level handlers
        ERR_NOT_FOUND,  # can't see async_setup's local import
        ERR_NOT_SUPPORTED,
    )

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

        connection.send_error(msg["id"], ERR_NOT_FOUND, "PHIL9000 is not set up")
    return entry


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
        users may define or trigger them.
        """
        runtime = current_runtime(hass)
        if runtime is None:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, NOT_LOADED)
            return None
        if admin and (connection.user is None or not connection.user.is_admin):
            connection.send_error(
                msg["id"], websocket_api.ERR_UNAUTHORIZED, "PHIL9000 requires an admin user"
            )
            return None
        return runtime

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
                    for behaviour in runtime.engine.behaviours.values()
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
                        # or {} per the sibling-guard rule (review #6):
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
        """Remove a behaviour permanently (engine + store) — a real delete.

        Dismiss keeps a row listed (the nightly's "stop learning this");
        this is the button for "make it gone".
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if runtime.engine.behaviours.get(msg["behaviour_id"]) is None:
            connection.send_error(
                msg["id"],
                websocket_api.ERR_NOT_FOUND,
                f"no behaviour {msg['behaviour_id']} to delete",
            )
            return
        runtime.engine.remove_behaviour(msg["behaviour_id"])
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
        connection.send_result(msg["id"])

        def push(row: dict[str, Any]) -> None:
            connection.send_message(websocket_api.event_message(msg["id"], row))

        def unsubscribe() -> None:
            if push in runtime.activity_subscribers:
                runtime.activity_subscribers.remove(push)

        runtime.activity_subscribers.append(push)
        connection.subscriptions[msg["id"]] = unsubscribe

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
        connection.send_result(msg["id"])

        def push(entry: dict[str, Any]) -> None:
            connection.send_message(websocket_api.event_message(msg["id"], entry))

        def unsubscribe() -> None:
            if push in runtime.analysis_log_subscribers:
                runtime.analysis_log_subscribers.remove(push)

        runtime.analysis_log_subscribers.append(push)
        connection.subscriptions[msg["id"]] = unsubscribe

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
            vol.Required("notes"): vol.All(str, vol.Length(max=2000)),
        }
    )
    @websocket_api.async_response
    async def handle_set_notes(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Save the user's notes on a learned pattern before proposing it.

        The learned counterpart of the recording notes box: text the authoring
        model is told alongside the pattern (plan E4). Persisted on the engine
        row so it survives a reload and rides into every Propose from then on.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        behaviour = runtime.engine.behaviours.get(msg[ATTR_BEHAVIOUR_ID])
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

    # -- recording (teach a rule by demonstration) --------------------------

    @websocket_api.websocket_command({"type": "phil9000/record_status"})
    @websocket_api.async_response
    async def handle_record_status(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        if (runtime := _require(hass, connection, msg)) is None:
            return
        # Re-evaluate per status: agent integrations can appear (or vanish)
        # after PHIL9000 set up; the flow offered by the panel follows.
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        runtime.llm_available = analysis.llm_route_available(hass, entry)
        connection.send_result(msg["id"], runtime.recording_snapshot())

    @websocket_api.websocket_command(
        {
            "type": "phil9000/record_mode",
            vol.Required("mode"): vol.In(["trigger", "action", "off"]),
        }
    )
    @websocket_api.async_response
    async def handle_record_mode(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Arm trigger/action capture, or stop it ("off")."""
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        async with runtime.recording_command():
            runtime.recording.set_mode(msg["mode"])
            connection.send_result(msg["id"], await runtime.async_commit_recording(hass))

    @websocket_api.websocket_command(
        {
            "type": "phil9000/record_remove",
            vol.Required("kind"): vol.In(["trigger", "action"]),
            vol.Required("item_id"): str,
        }
    )
    @websocket_api.async_response
    async def handle_record_remove(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Drop an irrelevant capture (the panel's × on a recorded row)."""
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        async with runtime.recording_command():
            if not runtime.recording.remove(msg["kind"], msg["item_id"]):
                connection.send_error(
                    msg["id"], websocket_api.ERR_NOT_FOUND, f"unknown item {msg['item_id']!r}"
                )
                return
            connection.send_result(msg["id"], await runtime.async_commit_recording(hass))

    @websocket_api.websocket_command(
        {
            "type": "phil9000/record_notes",
            vol.Required("notes"): vol.All(str, vol.Length(max=2000)),
        }
    )
    @websocket_api.async_response
    async def handle_record_notes(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Supporting notes: context for the LLM proposal."""
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        async with runtime.recording_command():
            runtime.recording.notes = msg["notes"].strip()
            runtime.recording.touch()
            connection.send_result(msg["id"], await runtime.async_commit_recording(hass))

    @websocket_api.websocket_command(
        {
            "type": "phil9000/record_clear",
            vol.Optional("kind"): vol.In(["trigger", "action"]),
        }
    )
    @websocket_api.async_response
    async def handle_record_clear(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Discard the recording session — or one capture bucket when kind is given."""
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        async with runtime.recording_command():
            if "kind" in msg:
                runtime.recording.clear_kind(msg["kind"])  # panel clear-all
            else:
                # A discarded demonstration takes its pending proposal back out
                # of the behaviour list — unless the user already confirmed it.
                proposal_id = runtime.recording.proposal_id
                runtime.recording.clear()
                pending = runtime.engine.behaviours.get(proposal_id or "")
                if pending is not None and pending.status is BehaviourStatus.CANDIDATE:
                    runtime.engine.remove_behaviour(proposal_id or "")
                    await runtime.async_persist_behaviours(hass)
            connection.send_result(msg["id"], await runtime.async_commit_recording(hass))

    async def _async_proposal(
        hass: HomeAssistant,
        connection: ActiveConnection,
        msg: dict[str, Any],
        *,
        message: str | None,
    ) -> None:
        """Shared body for propose/refine: one LLM turn over the demonstration."""
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        try:
            proposal = await analysis.async_run_recording_pass(
                hass, entry, runtime, message=message
            )
        except analysis.AnalysisUnavailableError as err:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
            return
        runtime.push_recording()
        connection.send_result(msg["id"], {"proposal": proposal})

    @websocket_api.websocket_command({"type": "phil9000/record_propose"})
    @websocket_api.async_response
    async def handle_record_propose(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        await _async_proposal(hass, connection, msg, message=None)

    @websocket_api.websocket_command(
        {
            "type": "phil9000/record_refine",
            vol.Required("message"): vol.All(str, vol.Length(min=1, max=DESCRIPTION_LIMIT)),
        }
    )
    @websocket_api.async_response
    async def handle_record_refine(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        await _async_proposal(hass, connection, msg, message=msg["message"])

    @websocket_api.websocket_command(
        {
            "type": "phil9000/record_save",
            vol.Optional("direct", default=False): bool,
            # A name typed by the user on the card beats the model's alias
            # and the derived suggestion in every path.
            vol.Optional("name"): vol.All(str, vol.Length(min=1, max=NAME_LIMIT)),
        }
    )
    @websocket_api.async_response
    async def handle_record_save(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """The gate: create the NATIVE Home Assistant automation from the staging.

        The staged proposal (or the mechanical direct build) is validated again
        against the household whitelist, then applied through HA's own
        machinery (validate → write automations.yaml → targeted reload). The
        registry row stores the id, description and the demo evidence; the
        session clears exactly as it did for old confirmations.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        import uuid
        from datetime import UTC, datetime

        from .automation_validate import validate_native_automation
        from .automation_writer import (
            async_get_item,
            async_lookup_entity_id,
        )

        async with runtime.recording_command():
            session = runtime.recording
            if msg["direct"]:
                try:
                    config = direct_native_automation(session)
                except ValueError as err:
                    connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
                    return
                name = suggest_native_name(config) or RECORDED_ROUTINE_FALLBACK
                description = (
                    "; ".join(summarise_automation(config))[:300]
                    or (f"Recorded: {session.notes.strip()}"[:300])
                )
                automation_id = f"{BEHAVIOUR_ID_PREFIX}{uuid.uuid4().hex[:12]}"
            elif session.proposal and session.proposal.get("native"):
                config = dict(session.proposal.get("config") or {})
                name = truncate_name(str(session.proposal.get("name") or RECORDED_ROUTINE_FALLBACK))
                if session.proposal.get("name_defaulted") or (
                    # Sessions staged before the marker existed fall back to the
                    # old name-based default (review #8 F5). A staged proposal
                    # WITH the marker is honoured exactly: a user who genuinely
                    # named their routine "Recorded routine" keeps it — the
                    # placeholder string alone no longer renames anything.
                    "name_defaulted" not in session.proposal and name == RECORDED_ROUTINE_FALLBACK
                ):
                    # Nobody chose a name (or a model that omitted the alias):
                    # derive it from the automation.
                    name = suggest_native_name(config) or name
                description = truncate_description(
                    str(session.proposal.get("description") or "").strip()
                    or "; ".join(summarise_automation(config))[:SUMMARY_FALLBACK_LIMIT]
                )
                automation_id = str(session.proposal.get("automation_id") or "")
                if not automation_id:
                    connection.send_error(
                        msg["id"], websocket_api.ERR_NOT_SUPPORTED, "the staged proposal has no id"
                    )
                    return
            else:
                connection.send_error(
                    msg["id"],
                    websocket_api.ERR_NOT_SUPPORTED,
                    "no proposal to create — press Propose automation first",
                )
                return
            user_name = truncate_name(str(msg.get("name") or ""))
            if user_name:
                name = user_name

            allowed = build_allowed_entities(
                runtime.observed_entities(hass),
                (capture.entity_id for capture in session.triggers),
                (capture.entity_id for capture in session.actions),
            )
            existing = (
                None
                if msg["direct"]
                else next((r for r in runtime.native_automations if r.id == automation_id), None)
            )
            if existing is None and not msg["direct"] and not session.triggers:
                # A pure refine edits an existing row and its session holds no
                # captures; if the row was deleted meanwhile (another tab),
                # there is no demo to carry over. Minting an empty one would
                # silently strip the provenance and hide the automation from
                # the nightly's reserved trigger keys (review #8 F2) — refuse
                # instead. A fresh proposal always has its demonstrated
                # triggers (the propose gate requires one), so this fires only
                # when a revision's target is gone.
                connection.send_error(
                    msg["id"],
                    websocket_api.ERR_NOT_FOUND,
                    "the automation this revision edits no longer exists — "
                    "discard it and record a new demonstration",
                )
                return
            if existing is not None:
                # A revision of an existing automation: its entities were taught
                # once already, so they stay legitimate even though the demo
                # session that created them is long spent.
                current = await async_get_item(hass, automation_id)
                allowed = build_allowed_entities(
                    allowed,
                    existing.demo_dict.get("entities") or (),
                    config=current,
                )
            report = validate_native_automation(
                config,
                allowed_entities=allowed,
                service_exists=ha_service_exists(hass),
            )
            if not report.ok:
                connection.send_error(
                    msg["id"],
                    websocket_api.ERR_NOT_SUPPORTED,
                    "the staged automation was refused: " + "; ".join(report.errors[:3]),
                )
                return
            # The write + registry-row tail is shared with the learned path
            # (async_commit_automation): the P9000 alias, HA's config collection,
            # the registry row carrying provenance through a revision.
            if existing is not None:
                demo = existing.demo  # the original teaching evidence survives
            else:
                demo = {
                    "triggers": [t.to_dict() for t in session.triggers],
                    "actions": [a.to_dict() for a in session.actions],
                    "notes": session.notes.strip(),
                    "entities": sorted(
                        {t.entity_id for t in session.triggers}
                        | {a.entity_id for a in session.actions}
                    ),
                }
            from .learned import async_commit_automation

            try:
                await async_commit_automation(
                    hass,
                    runtime,
                    automation_id=automation_id,
                    name=name,
                    description=description,
                    config=report.config,
                    demo=demo,
                    created_at=(
                        existing.created_at
                        if existing is not None
                        else datetime.now(UTC).isoformat()
                    ),
                    hits=existing.hits if existing is not None else 0,
                    # A revision keeps its provenance (D15): a learned automation
                    # refined and re-created stays learned — and on its tab.
                    source=existing.source if existing is not None else "recorded",
                )
            except Exception as err:  # noqa: BLE001 — surface HA's refusal as panel error
                connection.send_error(
                    msg["id"],
                    websocket_api.ERR_NOT_SUPPORTED,
                    f"Home Assistant could not apply the automation: {err}",
                )
                return
            runtime.recording.clear()
            await runtime.async_commit_recording(hass)
            _LOGGER.info("Created native automation %r (%s)", name, automation_id)
            connection.send_result(
                msg["id"],
                {
                    "behaviour_id": automation_id,
                    "entity_id": async_lookup_entity_id(hass, automation_id),
                },
            )

    @websocket_api.websocket_command({"type": "phil9000/native_delete", "automation_id": str})
    @websocket_api.async_response
    async def handle_native_delete(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Delete the native automation in HA and drop the registry row."""
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        from .automation_writer import async_delete_automation

        deleted_in_ha = await async_delete_automation(hass, msg["automation_id"])
        await runtime.async_remove_native(hass, msg["automation_id"])
        connection.send_result(msg["id"], {"deleted_in_ha": deleted_in_ha})

    @websocket_api.websocket_command(
        {
            "type": "phil9000/native_set_enabled",
            vol.Required("automation_id"): str,
            vol.Required("enabled"): bool,
        }
    )
    @websocket_api.async_response
    async def handle_native_set_enabled(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Pause/resume one created automation, in Home Assistant.

        Uses HA's own automation.turn_on/turn_off (the same switches the HA
        UI flips), so the automation and its traces survive untouched — unlike
        Delete this is fully reversible from either side.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        from homeassistant.exceptions import (  # function-local: purity guard
            HomeAssistantError,
        )

        from .automation_writer import (
            async_lookup_entity_id,
            automation_state,
        )

        if not any(r.id == msg["automation_id"] for r in runtime.native_automations):
            connection.send_error(
                msg["id"], websocket_api.ERR_NOT_FOUND, "PHIL9000 has no such automation"
            )
            return
        entity_id = async_lookup_entity_id(hass, msg["automation_id"])
        if entity_id is None or not hass.services.has_service("automation", "turn_off"):
            connection.send_error(
                msg["id"],
                websocket_api.ERR_NOT_FOUND,
                "the automation is not available in Home Assistant",
            )
            return
        try:
            await hass.services.async_call(
                "automation",
                "turn_on" if msg["enabled"] else "turn_off",
                {"entity_id": entity_id},
                blocking=True,
            )
        except HomeAssistantError as err:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
            return
        connection.send_result(
            msg["id"], {"entity_id": entity_id, **automation_state(hass, msg["automation_id"])}
        )

    @websocket_api.websocket_command(
        {
            "type": "phil9000/learned_create",
            vol.Required(ATTR_BEHAVIOUR_ID): str,
            # A name typed by the user on the card beats the pattern's name.
            vol.Optional("name"): vol.All(str, vol.Length(min=1, max=NAME_LIMIT)),
        }
    )
    @websocket_api.async_response
    async def handle_learned_create(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """The gate for a learned candidate: create its native automation (Phase 3).

        Same chain as every other proposal — deterministic compile, the
        household whitelist, HA's own validator, the writer — after which
        Home Assistant runs it and the registry row (with the pattern kept
        as evidence) replaces the engine row. Shared with the confirm
        service through ``runtime.async_confirm_to_native``.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        from .automation_writer import async_lookup_entity_id

        name = truncate_name(str(msg.get("name") or "")) or None
        try:
            record = await runtime.async_confirm_to_native(hass, msg[ATTR_BEHAVIOUR_ID], name=name)
        except (LearnedCreateError, ValueError) as err:
            _send_native_gate_error(connection, msg["id"], err)
            return
        _LOGGER.info("Learned behaviour %r created natively", record.name)
        connection.send_result(
            msg["id"],
            {
                "behaviour_id": record.id,
                "automation_id": record.id,
                "entity_id": async_lookup_entity_id(hass, record.id),
            },
        )

    @websocket_api.websocket_command(
        {
            "type": "phil9000/learned_author",
            vol.Required(ATTR_BEHAVIOUR_ID): str,
            # The per-proposal authoring choice: omit for the household default
            # (the model when one is configured, the deterministic build
            # otherwise); "deterministic" forces a build from the pattern.
            vol.Optional("mode"): vol.In(["llm", "deterministic"]),
        }
    )
    @websocket_api.async_response
    async def handle_learned_author(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Author a learned candidate's proposal draft on demand (plan E4).

        The learned counterpart of the recording flow's "✨ Propose automation":
        it runs the shared authoring switch (LLM when a route is available, the
        deterministic compile otherwise, with a loud deterministic fallback) and
        stores the validated draft on the candidate, so the card previews and
        Create builds exactly this. Nothing is written to Home Assistant here.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        behaviour = runtime.engine.behaviours.get(msg[ATTR_BEHAVIOUR_ID])
        if behaviour is None:
            connection.send_error(
                msg["id"],
                websocket_api.ERR_NOT_FOUND,
                f"no candidate {msg[ATTR_BEHAVIOUR_ID]} to draft",
            )
            return
        try:
            result = await analysis.async_author_learned(
                hass, entry, runtime, behaviour, mode=msg.get("mode")
            )
        except (analysis.AuthoringError, analysis.AnalysisUnavailableError, ValueError) as err:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
            return
        _LOGGER.info("Learned candidate %r drafted by %s", behaviour.name, result["authored_by"])
        connection.send_result(msg["id"], result)

    @websocket_api.websocket_command(
        {
            "type": "phil9000/refine_behaviour",
            vol.Required("behaviour_id"): str,
            vol.Required("message"): vol.All(str, vol.Length(min=1, max=DESCRIPTION_LIMIT)),
        }
    )
    @websocket_api.async_response
    async def handle_refine_behaviour(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Apply the user's wording to an already-created automation.

        Native rows (the registry) refine against HA's stored config and
        stage a revision the record_save gate applies to the same id. Legacy
        engine-behaviour rows (pre-migration leftovers) keep the dormant
        engine path until they are deleted.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        is_native = any(r.id == msg["behaviour_id"] for r in runtime.native_automations)
        try:
            if is_native:
                staged = await analysis.async_run_native_refine(
                    hass, entry, runtime, msg["behaviour_id"], msg["message"]
                )
                runtime.push_recording()
                connection.send_result(
                    msg["id"],
                    {"automation_id": staged["automation_id"], "reply": staged["summary"]},
                )
                return
            reply = await analysis.async_run_behaviour_refine(
                hass, entry, runtime, msg["behaviour_id"], msg["message"]
            )
        except analysis.AnalysisUnavailableError as err:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
            return
        connection.send_result(msg["id"], {"behaviour_id": msg["behaviour_id"], "reply": reply})

    @websocket_api.websocket_command({"type": "phil9000/subscribe_recording"})
    @websocket_api.async_response
    async def handle_subscribe_recording(
        hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Live recording session: one full snapshot per change."""
        if (runtime := _require(hass, connection, msg)) is None:
            return
        connection.send_result(msg["id"])

        def push(session: dict[str, Any]) -> None:
            connection.send_message(websocket_api.event_message(msg["id"], session))

        def unsubscribe() -> None:
            if push in runtime.recording_subscribers:
                runtime.recording_subscribers.remove(push)

        runtime.recording_subscribers.append(push)
        connection.subscriptions[msg["id"]] = unsubscribe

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
        handle_record_status,
        handle_record_mode,
        handle_record_remove,
        handle_record_notes,
        handle_record_clear,
        handle_record_propose,
        handle_record_refine,
        handle_record_save,
        handle_native_delete,
        handle_native_set_enabled,
        handle_learned_create,
        handle_learned_author,
        handle_refine_behaviour,
        handle_subscribe_recording,
    ):
        websocket_api.async_register_command(hass, handler)
