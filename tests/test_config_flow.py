"""Config/options flow tests plus corrupt-store robustness (harness)."""

from __future__ import annotations

from typing import Any

import pytest
import voluptuous as vol
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.phil9000.const import (
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    DEFAULT_OBSERVABLE_DOMAINS,
    DOMAIN,
    OPTION_AGENT_ID,
    OPTION_AI_ENABLED,
    OPTION_ANALYSIS_DAYS,
    OPTION_ANALYSIS_ENABLED,
    OPTION_COOLDOWN_DEFAULT,
    OPTION_CUSTOM_PROMPT,
)
from custom_components.phil9000.seed import end_of_work_day
from tests.helpers import (
    KITCHEN,
    OFFICE,
    behaviours_path,
    seed_behaviours,
    setup_entry,
)

pytest.importorskip("pytest_homeassistant_custom_component")


def _form_default(data_schema: vol.Schema | None, key_name: str) -> object:
    """The default value a data-schema field was shown with, if any."""
    assert data_schema is not None
    for marker in data_schema.schema:
        if isinstance(marker, vol.Marker) and marker.schema == key_name:
            default = getattr(marker, "default", vol.UNDEFINED)
            return default() if callable(default) else default
    raise AssertionError(f"{key_name!r} is not in the form schema")


def _form_names(result: Any) -> list[Any]:  # noqa: ANN401
    """The field names of a shown form's data schema."""
    data_schema = result["data_schema"]
    assert data_schema is not None
    return [getattr(k, "schema", k) for k in data_schema.schema]


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ENTITIES: ["binary_sensor", "switch"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ENTITIES] == ["binary_sensor", "switch"]
    assert result["options"][OPTION_ANALYSIS_ENABLED] is False
    assert result["options"][OPTION_COOLDOWN_DEFAULT] == 3600


async def test_user_flow_preselects_common_domains(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    # A one-click default: presence-ish domains ticked out of the box.
    assert _form_default(result["data_schema"], CONF_ENTITIES) == sorted(DEFAULT_OBSERVABLE_DOMAINS)


async def test_user_flow_requires_domains_then_recovers(
    hass: HomeAssistant,
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ENTITIES: []})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_entities"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ENTITIES: ["binary_sensor"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_options_flow_updates_settings_only(
    hass: HomeAssistant,
) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)  # explicit specs: [OFFICE, KITCHEN]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    # AI is on by default, so the LLM fields are inline on this one form.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            OPTION_AI_ENABLED: True,
            OPTION_COOLDOWN_DEFAULT: 1800,
            OPTION_ANALYSIS_ENABLED: True,
            OPTION_ANALYSIS_DAYS: 14,
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_ANALYSIS_ENABLED] is True
    assert entry.options[OPTION_ANALYSIS_DAYS] == 14
    assert entry.options[OPTION_COOLDOWN_DEFAULT] == 1800


async def test_options_flow_hides_llm_fields_when_ai_off(
    hass: HomeAssistant,
) -> None:
    """The master switch gates the whole LLM section of the form."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(
        hass,
        options={
            OPTION_AI_ENABLED: False,
            OPTION_AGENT_ID: "ai_task.openai",
            OPTION_CUSTOM_PROMPT: "Custom {summary}",
            OPTION_ANALYSIS_ENABLED: True,
            OPTION_ANALYSIS_DAYS: 21,
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    names = _form_names(result)
    assert OPTION_AGENT_ID not in names and OPTION_CUSTOM_PROMPT not in names
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {OPTION_AI_ENABLED: False, OPTION_COOLDOWN_DEFAULT: 3600},
    )
    await hass.async_block_till_done()

    # AI off: the single Submit is the save — no reveal step.
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_AI_ENABLED] is False
    # The hidden settings keep their stored values for when AI comes back.
    assert entry.options[OPTION_AGENT_ID] == "ai_task.openai"
    assert entry.options[OPTION_CUSTOM_PROMPT] == "Custom {summary}"
    assert entry.options[OPTION_ANALYSIS_ENABLED] is True
    assert entry.options[OPTION_ANALYSIS_DAYS] == 21


async def test_options_flow_reveals_llm_fields_when_ai_turns_on(
    hass: HomeAssistant,
) -> None:
    """Flipping AI on mid-form brings the LLM fields into view on the SAME
    step (keeping everything typed), and the next Submit saves it all."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass, options={OPTION_AI_ENABLED: False})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    names = _form_names(result)
    assert OPTION_AGENT_ID not in names
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_AI_ENABLED: True, OPTION_COOLDOWN_DEFAULT: 3600}
    )
    # Not saved yet: the LLM fields re-appear on this step instead.
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    names = _form_names(result)
    assert OPTION_AGENT_ID in names and OPTION_CUSTOM_PROMPT in names

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_ANALYSIS_ENABLED: True}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_AI_ENABLED] is True
    assert entry.options[OPTION_ANALYSIS_ENABLED] is True
    # What was typed before the reveal survives it.
    assert entry.options[OPTION_COOLDOWN_DEFAULT] == 3600


async def test_options_flow_never_touches_observations(
    hass: HomeAssistant,
) -> None:
    seed_behaviours(hass, end_of_work_day())
    # What is observed lives in the panel; the settings form leaves data alone.
    entry = await setup_entry(
        hass,
        data={
            CONF_ENTITIES: ["binary_sensor", "light.desk"],
            CONF_EXCLUDE_ENTITIES: [KITCHEN],
        },
    )
    data_before = dict(entry.data)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    # No subscription fields on the form anymore.
    form_schema = result["data_schema"]
    assert form_schema is not None
    field_names = [key if isinstance(key, str) else key.schema for key in form_schema.schema]
    assert CONF_ENTITIES not in field_names

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {OPTION_AI_ENABLED: False, OPTION_COOLDOWN_DEFAULT: 3600},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == data_before
    # Analysis options are not on this step: untouched.
    assert entry.options.get(OPTION_ANALYSIS_DAYS, 7) == 7


async def test_corrupt_behaviours_yaml_delays_setup(hass: HomeAssistant) -> None:
    # A behaviour entry missing its required fields must not boot PHIL9000
    # "empty" (a later save would destroy the file) — setup is retried.
    behaviours_path(hass).parent.mkdir(parents=True, exist_ok=True)
    behaviours_path(hass).write_text("behaviours:\n  - name: Broken\n")

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN, source=SOURCE_USER, data={CONF_ENTITIES: [OFFICE, KITCHEN]}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_options_flow_saves_a_valid_custom_prompt(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    # AI defaults on: the prompt field is on this very form. The field
    # prefills with the built-in template, so a save without touching it
    # stores exactly that (behaviour unchanged).
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_CUSTOM_PROMPT: "Look at this: {summary} — say JSON."}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_CUSTOM_PROMPT] == "Look at this: {summary} — say JSON."


async def test_options_flow_rejects_bad_custom_prompts(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)

    for bad in (
        "Never show the history.",  # no {summary}
        "Broken {summary} with a lone } brace",  # stray brace
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {OPTION_CUSTOM_PROMPT: bad}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        assert result["errors"]
        assert result["errors"]["base"] in ("prompt_needs_summary", "prompt_invalid")
        assert not entry.options.get(OPTION_CUSTOM_PROMPT)

    # A blank prompt clears back to the built-in (None), not an error.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_CUSTOM_PROMPT: ""}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_CUSTOM_PROMPT] is None


# -- the analysis agent picker --------------------------------------------------


async def _open_ai_step(hass: HomeAssistant, entry) -> Any:  # noqa: ANN001
    """Open the options form (AI on, so the LLM fields are on it)."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    names = _form_names(result)
    assert OPTION_AGENT_ID in names
    return result


def _agent_field(result):
    schema = result["data_schema"]
    for key, validator in schema.schema.items():
        name = key if isinstance(key, str) else key.schema
        if name == OPTION_AGENT_ID:
            return validator
    raise AssertionError("no agent_id field on the AI form")


async def test_llm_fields_inline_when_ai_on_absent_when_off(hass: HomeAssistant) -> None:
    """One form: the agent picker and prompt are on it exactly when AI is on."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    form_schema = result["data_schema"]
    assert form_schema is not None
    names = [getattr(k, "schema", k) for k in form_schema.schema]
    assert OPTION_AGENT_ID in names  # AI defaults on: fields are visible
    assert OPTION_CUSTOM_PROMPT in names
    assert names[0] == OPTION_AI_ENABLED  # the switch still leads


async def test_llm_fields_absent_when_ai_off(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass, options={OPTION_AI_ENABLED: False})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    form_schema = result["data_schema"]
    assert form_schema is not None
    names = [getattr(k, "schema", k) for k in form_schema.schema]
    assert OPTION_AGENT_ID not in names
    assert OPTION_CUSTOM_PROMPT not in names


async def test_agent_picker_prefers_task_agents(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    hass.states.async_set("conversation.default", "0", {})
    hass.states.async_set("ai_task.openai", "unknown", {})

    result = await _open_ai_step(hass, entry)
    config = _agent_field(result).config
    assert config["domain"] == ["ai_task"]  # conversation hidden while a task agent exists


async def test_agent_picker_falls_back_to_conversation(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    hass.states.async_set("conversation.default", "0", {})

    result = await _open_ai_step(hass, entry)
    config = _agent_field(result).config
    assert config["domain"] == ["conversation"]


async def test_agent_picker_keeps_a_saved_conversation_agent(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass, options={OPTION_AGENT_ID: "conversation.default"})
    hass.states.async_set("conversation.default", "0", {})
    hass.states.async_set("ai_task.openai", "unknown", {})

    result = await _open_ai_step(hass, entry)
    config = _agent_field(result).config
    # The saved value stays selectable even though task agents now win.
    listed = sorted(
        e if isinstance(e, str) else e.get("entity", str(e)) for e in config["include_entities"]
    )
    assert listed == ["ai_task.openai", "conversation.default"]


# -- the AI master switch ------------------------------------------------------


async def test_options_flow_ai_master_switch(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema_obj = result["data_schema"]
    assert schema_obj is not None
    rows = list(schema_obj.schema)
    names = [getattr(k, "schema", k) for k in rows]
    assert names[0] == OPTION_AI_ENABLED  # first field: the master switch
    # Pre-existing entries (no option saved yet) default to AI enabled.
    default = getattr(rows[0], "default", True)
    assert (default() if callable(default) else default) is True

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_AI_ENABLED: False, OPTION_COOLDOWN_DEFAULT: 3600}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_AI_ENABLED] is False


async def test_options_flow_ai_defaults_to_enabled(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    # A user saving the form without touching the switch keeps AI on — the
    # one-step form saves straight away.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_COOLDOWN_DEFAULT: 3600}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_AI_ENABLED] is True
