"""Config flow for PHIL9000: domain subscriptions + settings.

This module is Home Assistant-facing (only ever imported inside HA).

Setup asks for entity *domains* (a handful of toggles instead of hundreds of
entities); the options flow holds the analysis/notify settings only — what
gets observed (domains, per-entity adds and mutes) is managed live in the
PHIL9000 panel.
"""

from __future__ import annotations

from typing import Any, TypedDict

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .analyser import DEFAULT_LOOKBACK_DAYS, PROMPT_TEMPLATE
from .const import (
    CONF_ENTITIES,
    DEFAULT_COOLDOWN_DEFAULT,
    DEFAULT_OBSERVABLE_DOMAINS,
    DOMAIN,
    OBSERVABLE_DOMAIN_LABELS,
    OBSERVABLE_DOMAINS,
    OPTION_AGENT_ID,
    OPTION_AI_ENABLED,
    OPTION_ANALYSIS_DAYS,
    OPTION_ANALYSIS_ENABLED,
    OPTION_COOLDOWN_DEFAULT,
    OPTION_CUSTOM_PROMPT,
    OPTION_NOTIFY_ENTITY,
)


def _domain_picker() -> SelectSelector:
    """Checklist of the observable entity domains (a dozen or so options)."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=domain, label=OBSERVABLE_DOMAIN_LABELS.get(domain, domain))
                for domain in sorted(OBSERVABLE_DOMAINS)
            ],
            multiple=True,
            mode=SelectSelectorMode.LIST,
        )
    )


def _agent_selector(hass: HomeAssistant | None, current: str | None) -> EntitySelector:
    """Prefer ai_task agents; fall back to conversation agents when none.

    ai_task entities answer PHIL9000's structured prompt directly, and Home
    Assistant validates the reply against our schema before we parse it.
    Conversation agents add their own system prompt and style rules — real
    installs have silently lost analysis results that way — so they are only
    offered when no ai_task entity exists (older or conversation-only
    providers), and a previously saved conversation agent stays selectable.
    """
    ai_tasks = sorted(hass.states.async_entity_ids("ai_task")) if hass is not None else []
    if not ai_tasks:
        return EntitySelector(EntitySelectorConfig(domain="conversation"))
    if current and not current.startswith("ai_task."):
        return EntitySelector(EntitySelectorConfig(include_entities=[current, *ai_tasks]))
    return EntitySelector(EntitySelectorConfig(domain="ai_task"))


class Phil9000ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Initial setup: pick the entity domains PHIL9000 should observe."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            domains = user_input.get(CONF_ENTITIES) or []
            if not domains:
                errors["base"] = "no_entities"
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="PHIL9000",
                    data={CONF_ENTITIES: sorted(domains)},
                    options={
                        OPTION_AGENT_ID: None,
                        OPTION_NOTIFY_ENTITY: None,
                        OPTION_COOLDOWN_DEFAULT: DEFAULT_COOLDOWN_DEFAULT,
                        OPTION_ANALYSIS_ENABLED: False,
                        OPTION_ANALYSIS_DAYS: DEFAULT_LOOKBACK_DAYS,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ENTITIES, default=sorted(DEFAULT_OBSERVABLE_DOMAINS)
                ): _domain_picker()
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return Phil9000OptionsFlow()


class _Settings(TypedDict):
    """Everything the one-step options form can save."""

    ai_enabled: bool
    agent_id: str | None
    notify_entity: str | None
    cooldown_default: int
    analysis_enabled: bool
    analysis_days: int
    custom_prompt: str | None


class Phil9000OptionsFlow(OptionsFlow):
    """Analysis/notify settings (observation is managed in the panel).

    One form. The LLM fields (agent picker, prompt, nightly analysis) sit
    directly under the master switch whenever AI is on — opening settings
    with AI enabled always shows them. HA's config-flow UI cannot show or
    hide fields as a switch is flipped (verified on 2026.2/2026.10), so
    flipping AI on and pressing Submit brings the LLM fields into view on
    the same step before anything is saved; flipping it off saves straight
    away and the LLM settings keep their stored values for the next time
    AI comes back on.
    """

    def __init__(self) -> None:
        self._show_ai = False
        self._pending: dict[str, Any] = {}

    def _schema(self, current: dict[str, Any]) -> vol.Schema:
        fields: dict[Any, Any] = {
            # Master switch first: everything the LLM does hangs off it —
            # nightly/manual analysis and the Record proposal flow.
            vol.Required(
                OPTION_AI_ENABLED,
                default=current.get(OPTION_AI_ENABLED, True),
            ): BooleanSelector(),
        }
        if self._show_ai:
            fields.update(
                {
                    # Selector defaults are validated by voluptuous: only
                    # supply one when a value is actually configured,
                    # otherwise the key stays absent (blank = unset).
                    vol.Optional(
                        OPTION_AGENT_ID,
                        default=current.get(OPTION_AGENT_ID) or vol.UNDEFINED,
                    ): _agent_selector(self.hass, current.get(OPTION_AGENT_ID)),
                    # Prefill the prompt field with the built-in template so
                    # tweaks start from the real wording; blank restores it.
                    vol.Optional(
                        OPTION_CUSTOM_PROMPT,
                        default=current.get(OPTION_CUSTOM_PROMPT) or PROMPT_TEMPLATE,
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                    vol.Optional(
                        OPTION_ANALYSIS_ENABLED,
                        default=current.get(OPTION_ANALYSIS_ENABLED, False),
                    ): BooleanSelector(),
                    vol.Optional(
                        OPTION_ANALYSIS_DAYS,
                        default=current.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS),
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=90, step=1, mode=NumberSelectorMode.BOX)
                    ),
                }
            )
        fields.update(
            {
                vol.Optional(
                    OPTION_NOTIFY_ENTITY,
                    default=current.get(OPTION_NOTIFY_ENTITY) or vol.UNDEFINED,
                ): EntitySelector(EntitySelectorConfig(domain="notify")),
                vol.Optional(
                    OPTION_COOLDOWN_DEFAULT,
                    default=current.get(OPTION_COOLDOWN_DEFAULT, DEFAULT_COOLDOWN_DEFAULT),
                ): NumberSelector(
                    NumberSelectorConfig(min=0, max=86400, step=60, mode=NumberSelectorMode.BOX)
                ),
            }
        )
        return vol.Schema(fields)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = dict(self.config_entry.options)
        if user_input is None:
            self._show_ai = bool(current.get(OPTION_AI_ENABLED, True))
            return self.async_show_form(step_id="init", data_schema=self._schema(current))

        # Settings only: what gets observed (domains, per-entity adds and
        # mutes) is managed live in the PHIL9000 panel.
        user_input = {**self._pending, **user_input}
        ai_on = bool(user_input.get(OPTION_AI_ENABLED, True))
        if ai_on and not self._show_ai:
            # The switch was just flipped on: reveal the LLM fields on this
            # same step, keeping everything typed so far. Nothing saves
            # until the next Submit, so half-configured AI settings cannot
            # land by accident.
            self._show_ai = True
            self._pending = dict(user_input)
            return self.async_show_form(
                step_id="init", data_schema=self._schema({**current, **user_input})
            )

        settings = _Settings(
            ai_enabled=ai_on,
            agent_id=current.get(OPTION_AGENT_ID),
            notify_entity=(user_input.get(OPTION_NOTIFY_ENTITY) or "").strip() or None,
            cooldown_default=int(user_input.get(OPTION_COOLDOWN_DEFAULT, DEFAULT_COOLDOWN_DEFAULT)),
            analysis_enabled=bool(current.get(OPTION_ANALYSIS_ENABLED, False)),
            analysis_days=int(current.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS)),
            custom_prompt=current.get(OPTION_CUSTOM_PROMPT),
        )
        if self._show_ai:
            # With the LLM fields on screen their submitted values win —
            # including when AI was switched off in this same Submit, since
            # storing what the user could see is the honest outcome.
            template = (user_input.get(OPTION_CUSTOM_PROMPT) or "").strip() or None
            if template is not None:
                error = _validate_prompt_template(template)
                if error:
                    return self.async_show_form(
                        step_id="init",
                        data_schema=self._schema({**current, **user_input}),
                        errors={"base": error},
                    )
            settings["custom_prompt"] = template
            settings["agent_id"] = (user_input.get(OPTION_AGENT_ID) or "").strip() or None
            settings["analysis_enabled"] = bool(user_input.get(OPTION_ANALYSIS_ENABLED, False))
            settings["analysis_days"] = int(
                user_input.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS)
            )
        # AI off: the LLM settings keep their stored values (untouched,
        # ready for when AI comes back on); the runtime gates on the
        # switch itself, so nothing else needs changing.
        return self._save(settings)

    def _save(self, settings: _Settings) -> ConfigFlowResult:
        return self.async_create_entry(
            title="",
            data={
                OPTION_AI_ENABLED: settings["ai_enabled"],
                OPTION_AGENT_ID: settings["agent_id"],
                OPTION_NOTIFY_ENTITY: settings["notify_entity"],
                OPTION_COOLDOWN_DEFAULT: settings["cooldown_default"],
                OPTION_ANALYSIS_ENABLED: settings["analysis_enabled"],
                OPTION_ANALYSIS_DAYS: settings["analysis_days"],
                OPTION_CUSTOM_PROMPT: settings["custom_prompt"],
            },
        )


def _validate_prompt_template(template: str) -> str | None:
    """None when the template is usable, else a strings.json error key.

    The parser's guardrails are prompt-independent, so a custom template
    cannot break safety — but a prompt without ``{summary}`` would hide the
    history from the LLM entirely, and stray braces would crash the format.
    """
    if "{summary}" not in template:
        return "prompt_needs_summary"
    try:
        template.format(summary="", known="", cap=0)
    except (KeyError, IndexError, ValueError):
        return "prompt_invalid"
    return None
