"""Recording-session websocket commands (from websocket_api.py).

Teach-a-rule-by-demonstration: session status/mode/notes/clear plus the
proposal trio — propose, refine, and save, where save is the Create gate
that turns a demonstration into a native Home Assistant automation. The
shared preamble helpers stay in ``websocket_api``; this module registers
its own handlers from ``async_register``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from . import analysis
from .automation_presentation import suggest_native_name, summary_fallback
from .automation_validate import build_allowed_entities, ha_service_exists
from .const import (
    DESCRIPTION_LIMIT,
    NAME_LIMIT,
    NOTES_LIMIT,
    RECORDED_ROUTINE_FALLBACK,
    SUMMARY_FALLBACK_LIMIT,
    truncate_description,
    truncate_name,
)
from .models import BehaviourStatus
from .recording import direct_native_automation, mint_id
from .websocket_api import (
    _entry_or_error,
    _require,
    _send_native_gate_error,
)

if TYPE_CHECKING:
    from homeassistant.components.websocket_api import ActiveConnection
    from homeassistant.core import HomeAssistant


_LOGGER = logging.getLogger(__name__)


def async_register(hass: HomeAssistant) -> None:
    """Register this family's commands (idempotent per HA run)."""
    import voluptuous as vol  # function-local: purity guard
    from homeassistant.components import (  # function-local: purity guard
        websocket_api,
    )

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
        """Drop an irrelevant capture (the panel's × on a captured row)."""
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
            vol.Required("notes"): vol.All(str, vol.Length(max=NOTES_LIMIT)),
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
                pending = runtime.behaviours.get(proposal_id or "")
                if pending is not None and pending.status is BehaviourStatus.CANDIDATE:
                    runtime.behaviours.pop(proposal_id or "", None)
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
            # A refusal is ordinary feedback (no agent configured, a
            # demonstration that cannot be compiled), but it must leave a
            # trace: the refusals raised BEFORE llm_pass — the compile gate
            # and the preamble — write no analysis-log entry, so the panel
            # banner was the only record, and a banner a refresh wiped made
            # the whole attempt invisible.
            _LOGGER.info("PHIL9000 recording proposal refused: %s", err)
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
                    config = direct_native_automation(
                        session, press_triggers=runtime.press_triggers
                    )
                except ValueError as err:
                    connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
                    return
                name = suggest_native_name(config) or RECORDED_ROUTINE_FALLBACK
                description = (
                    summary_fallback(config)
                    or (f"Recorded: {session.notes.strip()}"[:SUMMARY_FALLBACK_LIMIT])
                )
                automation_id = mint_id()
            elif session.proposal and session.proposal.get("native"):
                config = dict(session.proposal.get("config") or {})
                name = truncate_name(str(session.proposal.get("name") or RECORDED_ROUTINE_FALLBACK))
                if session.proposal.get("name_defaulted"):
                    # Nobody chose a name (or a model that omitted the alias):
                    # derive it from the automation. The marker is the whole
                    # rule (v0.20.1: the pre-marker fallback-by-name is gone —
                    # every staged proposal carries it, so a name is a name).
                    name = suggest_native_name(config) or name
                description = truncate_description(
                    str(session.proposal.get("description") or "").strip()
                    or summary_fallback(config)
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
                runtime.observed_entities(hass), session.taught_entities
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
                # the nightly's reserved trigger keys — refuse
                # instead. A fresh proposal always has its demonstrated
                # triggers (the propose gate requires one), so this fires
                # when a revision's target is gone OR when the user cleared
                # the trigger bucket after staging —
                # either way there is no evidence to create from, so one
                # message states both facts and the same remedy.
                # Routed through the create-gate error mapper (3.7): a row
                # that is gone is the ValueError → ERR_NOT_FOUND case of that
                # one mapping — the same answer set_status gives when
                # require_behaviour cannot find its row.
                _send_native_gate_error(
                    connection,
                    msg["id"],
                    ValueError(
                        "the staged proposal has no demonstrated trigger and its "
                        "automation no longer exists to revise — discard it and "
                        "record a new demonstration",
                    ),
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

    for handler in (
        handle_record_status,
        handle_record_mode,
        handle_record_remove,
        handle_record_notes,
        handle_record_clear,
        handle_record_propose,
        handle_record_refine,
        handle_record_save,
    ):
        websocket_api.async_register_command(hass, handler)
