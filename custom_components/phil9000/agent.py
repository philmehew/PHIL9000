"""The agent transport and capability layer (split from analysis.py, refactor 2.1).

Conversation/ai_task dispatch, timeout, the YAML negotiation loop and the
JSON-repair retry — everything that talks to the household LLM, plus the
two predicates that decide whether an LLM route exists and is wanted.
HA access stays function-local/TYPE_CHECKING-guarded (purity guard) except
where noted; the injectable ``AgentCall`` seam is the tests' door.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .analyser import (
    extract_reply_json,
)
from .analysis_log import log_run
from .const import (
    AGENT_TUNING_HINT,
    OPTION_AGENT_ID,
    OPTION_AI_ENABLED,
    REPAIR_PREVIOUS_LIMIT,
    REPLY_HEAD_LIMIT,
)
from .errors import AnalysisUnavailableError
from .prompts import extract_automation_yaml

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)

AgentCall = Callable[[Any, "str | None", str], Awaitable[str]]

# A hung conversation agent must not hold the in-flight guard until restart.
AGENT_TIMEOUT_SECONDS = 600


def _repair_prompt(*, prompt: str, failure: str, retry: str, previous: str) -> str:
    """A retry message: the FULL original brief, the failure stated plainly,
    and the previous reply. Restating the whole instructions (not just the
    broken tail) is what lets a truncated answer re-derive correctly.
    """
    return (
        f"{prompt}\n\nIMPORTANT: {failure}. {retry}\n\n"
        f"Previous reply:\n{previous.strip()[:REPAIR_PREVIOUS_LIMIT]}"
    )


# Repair instructions when the failure was the FORMAT: one shared wording,
# so every pass asks for the reply shape the same way.
_YAML_ONLY_RETRY = (
    "Reply with ONLY one Home Assistant automation as YAML — a single "
    "mapping with `triggers` and `actions`, no prose, no analysis."
)

# (raw config) -> (validator-normalised accepted config, "") or
# (None, user-visible refusal detail).
_AutomationValidator = Callable[[dict[str, Any]], tuple[dict[str, Any] | None, str]]


def _reply_head(reply: str) -> str:
    """The first words of a reply, quoted in not-YAML error messages."""
    return " ".join(reply.split())[:REPLY_HEAD_LIMIT]


async def _negotiate_automation(
    runtime: Phil9000Runtime,
    reply: str,
    *,
    prompt: str,
    call: AgentCall,
    hass: HomeAssistant,
    agent_id: str | None,
    validate: _AutomationValidator,
    retry_hint: Callable[[str], str],
    terminal: Callable[[str, str, str], Exception],
) -> tuple[dict[str, Any], str]:
    """One agent negotiation to an ACCEPTED automation — the single loop.

    parse → validate → (on either failure) one repair retry restating the
    full brief → parse → validate again. Shared by every YAML pass
    (recording proposals, native refines, learned pattern authoring) so the
    retry protocol, the not-YAML evidence line and the repair phrasing
    cannot drift between them. ``validate`` decides acceptance and returns
    the validator's normalised config; ``retry_hint(kind)`` phrases the
    repair for the failure kind ("yaml" or "refused"); ``terminal(kind,
    detail, last_reply)`` builds the pass-appropriate error — the recording
    and refine passes raise AnalysisUnavailableError, the learned pass
    raises AuthoringError so its caller falls back to the deterministic
    build loudly. Returns the accepted config plus the reply it came from
    (a caller quoting the model must quote its LAST text).
    """
    retries = 1
    while True:
        config = extract_automation_yaml(reply)
        if config is None:
            kind, detail = "yaml", ""
        else:
            accepted, detail = validate(config)
            if accepted is not None:
                return accepted, reply
            kind = "refused"
        if not retries:
            raise terminal(kind, detail, reply)
        retries -= 1
        log_run(
            runtime,
            "info",
            "The reply was not automation YAML — asking again (one retry)"
            if kind == "yaml"
            else f"The draft was refused: {detail} — asking again (one retry)",
        )
        repair = _repair_prompt(
            prompt=prompt,
            failure=(
                "your previous reply was not valid automation YAML"
                if kind == "yaml"
                else f"your previous automation was refused: {detail}"
            ),
            retry=retry_hint(kind),
            previous=reply,
        )
        reply = await _ask_agent(call, hass, agent_id, repair)


async def _ask_agent(
    call: AgentCall, hass: HomeAssistant, agent_id: str | None, prompt: str
) -> str:
    """One agent call whose transport failure becomes a friendly error.

    Every pass shows the same “agent call failed: …” wording instead of a raw
    TimeoutError, whether the failure happens before or after a repair retry.
    """
    try:
        return await call(hass, agent_id, prompt)
    except AnalysisUnavailableError:
        raise
    except Exception as err:  # noqa: BLE001 — surface as a friendly error
        raise AnalysisUnavailableError(f"agent call failed: {err}") from err


async def _call_agent_with_json_repair(
    runtime: Phil9000Runtime,
    hass: HomeAssistant,
    agent_id: str | None,
    prompt: str,
    call: AgentCall,
) -> str:
    """Ask the agent for JSON; when the reply carries none, retry once.

    Wraps both LLM passes (nightly analysis + recording proposals). The
    first reply may be prose — HA's ai_task system persona makes small
    models analyze instead of emitting JSON — or a JSON tail truncated by
    a small max-tokens. The retry re-sends the FULL original instructions
    (not just the broken text) so a truncated reply can be re-derived, and
    states the failure plainly; whichever reply comes back second, the
    pass's own parser judges it and its error carries the evidence.
    """
    reply = await _ask_agent(call, hass, agent_id, prompt)
    if extract_reply_json(reply) is not None:
        return reply
    log_run(runtime, "info", "The reply was not JSON — asking the agent to reformat (one retry)")
    repair = _repair_prompt(
        prompt=prompt,
        failure="your previous reply (shown below) was not valid JSON",
        retry=(
            "Reply with ONLY the corrected JSON object — your very first character must be "
            "\u201c{\u201d and your very last \u201c}\u201d — "
            "no prose, no markdown, no code fences."
        ),
        previous=reply,
    )
    second = await _ask_agent(call, hass, agent_id, repair)
    log_run(
        runtime,
        "info",
        "The reformat retry "
        + ("returned JSON" if extract_reply_json(second) is not None else "also was not JSON"),
    )
    return second


def _dig(data: object, *keys: str) -> Any:
    """Walk nested JSON values, yielding None when a key path doesn't hold."""
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def llm_route_available(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether this household has a real LLM route for proposals.

    The AI master switch comes first — with it off, the household gets
    pure-matching PHIL9000: no analysis, no propose/refine flow.

    Otherwise a configured agent counts; unconfigured, any installed agent
    integration's entities do too (they back the default conversation
    agent). HA's built-in ``conversation.home_assistant`` is an intent
    matcher rather than a model — it cannot generalise a demonstration
    into steps and service calls — so it does not count. Households with
    no route get the panel's simplified record flow: Create automation
    builds exactly what was demonstrated, mechanically.
    """
    if not ai_enabled(entry):
        return False
    if str(entry.options.get(OPTION_AGENT_ID) or "").strip():
        return True
    for domain in ("conversation", "ai_task"):
        for entity_id in hass.states.async_entity_ids(domain):
            if entity_id != "conversation.home_assistant":
                return True
    return False


def ai_enabled(entry: ConfigEntry) -> bool:
    """The AI master switch (OPTION_AI_ENABLED); defaults to enabled."""
    return bool(entry.options.get(OPTION_AI_ENABLED, True))


async def async_call_agent(hass: HomeAssistant, agent_id: str | None, prompt: str) -> str:
    """Ask the household's LLM agent (no API keys of our own).

    Two routes, picked by the configured agent's domain:

    - ``ai_task.*`` — HA's purpose-built structured-data route. The reply's
      shape is the one ANALYSIS_REPLY_SCHEMA documents (enforced by PHIL9000's
      reply parser; HA-side schema validation is deliberately not requested yet
      — see ``_async_call_ai_task_agent``), and no voice-assistant system
      prompt, tool set or word limit stands between the analysis and its JSON
      (a real install
      spent months silently losing results to a conversation agent whose
      instructions demanded one-sentence plain-text replies).
    - ``conversation.*`` (or blank) — the household conversation agent.

    Bounded: a hung agent call would otherwise hold the in-flight guard
    (and block every later run) until Home Assistant restarts.
    """
    if agent_id and agent_id.startswith("ai_task."):
        return await _async_call_ai_task_agent(hass, agent_id, prompt)
    payload: dict[str, Any] = {"text": prompt}
    if agent_id:
        payload["agent_id"] = agent_id
    try:
        async with asyncio.timeout(AGENT_TIMEOUT_SECONDS):
            response = await hass.services.async_call(
                "conversation", "process", payload, blocking=True, return_response=True
            )
    except TimeoutError:
        raise AnalysisUnavailableError(
            f"conversation agent call timed out after {AGENT_TIMEOUT_SECONDS // 60} minutes"
        ) from None
    # response shape: {"response": {"speech": {"plain": {"speech": "..."}}}}
    return str(_dig(response, "response", "speech", "plain", "speech") or "")


async def _async_call_ai_task_agent(hass: HomeAssistant, agent_id: str, prompt: str) -> str:
    """Run the analysis as an ai_task data-generation task."""
    import json

    from homeassistant.components import ai_task  # function-local: purity guard

    try:
        async with asyncio.timeout(AGENT_TIMEOUT_SECONDS):
            result = await ai_task.async_generate_data(
                hass,
                task_name="PHIL9000 pattern analysis",
                entity_id=agent_id,
                instructions=prompt,
                # No "structure": HA 2026.11's merged LLM custom serializer
                # (helpers/llm.py) forwards probatio's UNSUPPORTED sentinel
                # into to_openapi for JSON-Schema-derived nodes, which dies
                # with "'_Unsupported' object is not subscriptable" before
                # any request is sent. PHIL9000's reply parser enforces the
                # same contract (ANALYSIS_REPLY_SCHEMA documents it), so the
                # schema is validation we can re-add once HA fixes the
                # sentinel handling.
            )
    except TimeoutError:
        raise AnalysisUnavailableError(
            f"AI task agent call timed out after {AGENT_TIMEOUT_SECONDS // 60} minutes"
        ) from None
    except AnalysisUnavailableError:
        raise
    except Exception as err:  # noqa: BLE001 — surface as a friendly service error
        raise AnalysisUnavailableError(f"AI task agent call failed: {err}") from err
    data = result.data
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        return json.dumps(data)
    raise AnalysisUnavailableError(
        f"the AI task agent returned {type(data).__name__} instead of text or structured data — "
        + AGENT_TUNING_HINT
    )


DEFAULT_AGENT_LABEL = "the default conversation agent"


def _pass_preamble(
    entry: ConfigEntry, *, use: str, agent_call: AgentCall | None = None
) -> tuple[str | None, AgentCall]:
    """What every LLM pass needs before it can ask (refactor 3.2).

    The AI master switch refused with the per-pass verb, the configured
    agent id (None means the default agent), and the injectable-call
    fallback — one definition so a new pass cannot skip the check or
    invent its own fallback.
    """
    if not ai_enabled(entry):
        raise AnalysisUnavailableError(
            f"AI is disabled in PHIL9000's settings — enable it to {use}"
        )
    agent_id = entry.options.get(OPTION_AGENT_ID)
    return agent_id, agent_call or async_call_agent


def _log_sending(
    runtime: Phil9000Runtime,
    prompt: str,
    agent_id: str | None,
    *,
    what: str,
    note: str,
    size: str | None = None,
) -> None:
    """The one shape of the “we are asking the model now” log line (3.2):
    size, addressee (``DEFAULT_AGENT_LABEL`` when none is configured) and
    the pass's own expectation of how long it will take. ``size`` lets a
    pass report the figure that reads well for its prompt (the nightly
    sends kilobytes, a demonstration a few thousand characters)."""
    log_run(
        runtime,
        "info",
        f"Sending the {what} ({size if size is not None else len(prompt)} chars)"
        f" to {agent_id or DEFAULT_AGENT_LABEL} — {note}",
    )
