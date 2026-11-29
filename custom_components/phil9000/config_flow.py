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


class _CoreSettings(TypedDict):
    """Settings gathered on the first step (the AI step adds the LLM ones)."""

    ai_enabled: bool
    agent_id: str | None
    notify_entity: str | None
    cooldown_default: int
    analysis_enabled: bool
    analysis_days: int
    custom_prompt: str | None


class Phil9000OptionsFlow(OptionsFlow):
    """Analysis/notify settings (observation is managed in the panel).

    The LLM fields (agent picker, prompt, nightly analysis) live on a second
    step that only appears while the AI master switch is on — with AI off the
    first form is the whole story and nothing gets saved until Submit.
    """

    def __init__(self) -> None:
        self._core: _CoreSettings | None = None

    def _core_schema(self, current: dict[str, Any]) -> vol.Schema:
        return vol.Schema(
            {
                # Master switch first: everything the LLM does hangs off it —
                # nightly/manual analysis and the Record proposal flow. Off =
                # pure matching; the LLM step below disappears with it.
                vol.Required(
                    OPTION_AI_ENABLED,
                    default=current.get(OPTION_AI_ENABLED, True),
                ): BooleanSelector(),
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

    def _ai_schema(self, current: dict[str, Any]) -> vol.Schema:
        # Prefill the prompt field with the built-in template so tweaks start
        # from the real wording; a blank value restores the built-in.
        return vol.Schema(
            {
                # Selector defaults are validated by voluptuous: only supply
                # one when a value is actually configured, otherwise the key
                # stays absent (blank = unset).
                vol.Optional(
                    OPTION_AGENT_ID,
                    default=current.get(OPTION_AGENT_ID) or vol.UNDEFINED,
                ): _agent_selector(self.hass, current.get(OPTION_AGENT_ID)),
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

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = dict(self.config_entry.options)
        if user_input is not None:
            # Settings only: what gets observed (domains, per-entity adds and
            # mutes) is managed live in the PHIL9000 panel.
            ai_on = bool(user_input.get(OPTION_AI_ENABLED, True))
            self._core = {
                "ai_enabled": ai_on,
                "agent_id": current.get(OPTION_AGENT_ID),
                "notify_entity": (user_input.get(OPTION_NOTIFY_ENTITY) or "").strip() or None,
                "cooldown_default": int(
                    user_input.get(OPTION_COOLDOWN_DEFAULT, DEFAULT_COOLDOWN_DEFAULT)
                ),
                "analysis_enabled": bool(current.get(OPTION_ANALYSIS_ENABLED, False)),
                "analysis_days": int(current.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS)),
                "custom_prompt": current.get(OPTION_CUSTOM_PROMPT),
            }
            if ai_on:
                return await self.async_step_ai()
            # AI off: the LLM settings keep their stored values (untouched,
            # ready for when AI comes back on); the runtime gates on the
            # switch itself, so nothing else needs changing.
            return self._save(self._core)

        return self.async_show_form(
            step_id="init", data_schema=self._core_schema(current), last_step=False
        )

    async def async_step_ai(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = dict(self.config_entry.options)
        if user_input is None:
            return self.async_show_form(step_id="ai", data_schema=self._ai_schema(current))

        core = self._core or _CoreSettings(
            ai_enabled=True,
            agent_id=current.get(OPTION_AGENT_ID),
            notify_entity=current.get(OPTION_NOTIFY_ENTITY),
            cooldown_default=DEFAULT_COOLDOWN_DEFAULT,
            analysis_enabled=bool(current.get(OPTION_ANALYSIS_ENABLED, False)),
            analysis_days=int(current.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS)),
            custom_prompt=current.get(OPTION_CUSTOM_PROMPT),
        )
        template = (user_input.get(OPTION_CUSTOM_PROMPT) or "").strip() or None
        if template is not None:
            error = _validate_prompt_template(template)
            if error:
                return self.async_show_form(
                    step_id="ai",
                    data_schema=self._ai_schema({**current, **user_input}),
                    errors={"base": error},
                )
        core["agent_id"] = (user_input.get(OPTION_AGENT_ID) or "").strip() or None
        core["custom_prompt"] = template
        core["analysis_enabled"] = bool(user_input.get(OPTION_ANALYSIS_ENABLED, False))
        core["analysis_days"] = int(user_input.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS))
        return self._save(core)

    def _save(self, settings: _CoreSettings) -> ConfigFlowResult:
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
