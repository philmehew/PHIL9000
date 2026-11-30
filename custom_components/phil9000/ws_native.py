"""Native-automation websocket commands (split from websocket_api.py, refactor 2.3).

The created-automation lifecycle (delete, enable/disable) and the
learned-pattern route onto the same path: create, author, refine. Every
write goes through the same commit helpers as the recording Create gate,
and the same create-gate error mapping answers failures.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from . import analysis
from .automation_writer import (
    automation_state,
)
from .const import (
    ATTR_BEHAVIOUR_ID,
    DESCRIPTION_LIMIT,
    NAME_LIMIT,
    truncate_name,
)
from .learned import LearnedCreateError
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
        behaviour = runtime.behaviours.get(msg[ATTR_BEHAVIOUR_ID])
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
        stage a revision the record_save gate applies to the same id.
        Refactor 1.8 retired the legacy JSON refine pipeline: a legacy row
        is converted (Confirm) or deleted, not refined.
        """
        if (runtime := _require(hass, connection, msg, admin=True)) is None:
            return
        if (entry := _entry_or_error(hass, connection, msg)) is None:
            return
        if not any(r.id == msg["behaviour_id"] for r in runtime.native_automations):
            connection.send_error(
                msg["id"],
                websocket_api.ERR_NOT_FOUND,
                "only created automations can be refined — a legacy row is "
                "converted (Confirm) or deleted",
            )
            return
        try:
            staged = await analysis.async_run_native_refine(
                hass, entry, runtime, msg["behaviour_id"], msg["message"]
            )
        except analysis.AnalysisUnavailableError as err:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_SUPPORTED, str(err))
            return
        runtime.push_recording()
        connection.send_result(
            msg["id"],
            {"automation_id": staged["automation_id"], "reply": staged["summary"]},
        )

    for handler in (
        handle_native_delete,
        handle_native_set_enabled,
        handle_learned_create,
        handle_learned_author,
        handle_refine_behaviour,
    ):
        websocket_api.async_register_command(hass, handler)
