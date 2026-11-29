"""Home Assistant plumbing for the optional LLM analyser and activity feed.

Reads observation history from HA's recorder, asks the household's
Assist/conversation agent to refine candidate patterns and propose new ones,
and ingests the schema-validated output (see analyser.py). Nothing here ever
acts: proposals are inert until the user confirms them. The recorder and
agent are injected-able for deterministic tests.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import yaml

from .activity import DEFAULT_LIMIT, dedupe_activity, ring_history
from .analyser import (
    DEFAULT_LOOKBACK_DAYS,
    build_prompt,
    extract_reply_json,
    parse_analysis_reply,
    summarise_history,
)
from .automation_validate import automation_entities, validate_native_automation
from .const import (
    ANALYSIS_LOG_LIMIT,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    OPTION_AGENT_ID,
    OPTION_AI_ENABLED,
    OPTION_ANALYSIS_DAYS,
    OPTION_CUSTOM_PROMPT,
)
from .models import Behaviour, BehaviourStatus
from .notifier import async_notify
from .recording import (
    BEHAVIOUR_ID_PREFIX,
    build_behaviour_refine_prompt,
    build_native_recording_prompt,
    build_native_refine_prompt,
    extract_automation_yaml,
    parse_automation_reply,
    refine_session_from_behaviour,
    suggest_native_name,
    summarise_automation,
)
from .subscriptions import Subscriptions, registry_is_noise

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)

# Injectable seams for tests: history provider and agent call.
HistoryProvider = Callable[[], Awaitable[dict[str, list[tuple[datetime, str]]]]]
AgentCall = Callable[[Any, "str | None", str], Awaitable[str]]


class AnalysisUnavailableError(Exception):
    """Raised when a run cannot proceed (no recorder, no history, agent error)."""


# A hung conversation agent must not hold the in-flight guard until restart.
AGENT_TIMEOUT_SECONDS = 600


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
    reply = await call(hass, agent_id, prompt)
    if extract_reply_json(reply) is not None:
        return reply
    _log_run(runtime, "info", "The reply was not JSON — asking the agent to reformat (one retry)")
    repair = (
        f"{prompt}\n\n"
        "IMPORTANT: your previous reply (shown below) was not valid JSON. Reply with "
        "ONLY the corrected JSON object — your very first character must be \u201c{\u201d "
        "and your very last \u201c}\u201d — no prose, no markdown, no code fences.\n\n"
        f"Previous reply:\n{reply.strip()[:800]}"
    )
    second = await call(hass, agent_id, repair)
    _log_run(
        runtime,
        "info",
        "The reformat retry "
        + ("returned JSON" if extract_reply_json(second) is not None else "also was not JSON"),
    )
    return second


async def async_collect_history(
    hass: HomeAssistant, entity_ids: list[str], days: int
) -> dict[str, list[tuple[datetime, str]]]:
    """State-change history per entity, read from HA's recorder.

    One recorder query for the whole entity list: whole-domain subscriptions
    can mean hundreds of entities, and a query per entity meant hundreds of
    database round-trips per analysis run. (``get_significant_states`` is the
    batch API — ``state_changes_during_period`` takes a single entity id.)
    """
    from homeassistant.components.recorder import (  # function-local: purity guard
        history,
    )

    if "recorder" not in hass.config.components:
        raise AnalysisUnavailableError(
            "the recorder/history integration is not available, so PHIL9000 has "
            "no history to analyse"
        )
    if not entity_ids:
        return {}
    start = datetime.now(UTC) - timedelta(days=days)
    try:
        changes = await hass.async_add_executor_job(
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
        _LOGGER.warning("Could not read history for the analysis", exc_info=True)
        raise AnalysisUnavailableError(f"reading history failed: {err}") from err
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

    Reads the recorder — HA's single central activity log — in one query,
    marks attribute-only rows as non-changes, derives old_state from the
    previous recorded state, and merges through dedupe_activity (newest
    first, capped). The window is a week but the cap usually binds first
    (with availability/no-change rows filtered, even busy homes rarely
    produce 1000 real changes faster than that); the query stays a single
    indexed read, and the cap bounds the websocket payload.
    """
    from homeassistant.components.recorder import (  # function-local: purity guard
        history,
    )

    if "recorder" not in hass.config.components:
        raise AnalysisUnavailableError(
            "the recorder/history integration is not available, so PHIL9000 has no activity to show"
        )
    if not entity_ids:
        return []
    start = datetime.now(UTC) - timedelta(hours=ACTIVITY_LOOKBACK_HOURS)
    try:
        # get_significant_states: the batch API (a list of entity ids in one
        # query). It returns rows ascending (oldest first) and excludes
        # attribute-only changes by default.
        changes = await hass.async_add_executor_job(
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
    except Exception as err:  # noqa: BLE001 — the panel must see the reason
        _LOGGER.warning("Could not read activity for the feed", exc_info=True)
        raise AnalysisUnavailableError(f"reading activity failed: {err}") from err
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

    - ``ai_task.*`` — HA's purpose-built structured-data route. The reply
      is validated against ANALYSIS_REPLY_SCHEMA by Home Assistant before
      PHIL9000 sees it, and no voice-assistant system prompt, tool set or
      word limit stands between the analysis and its JSON (a real install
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
        "check the agent's model and max-tokens settings"
    )


def _expand_specs(hass: HomeAssistant, specs: list[str], exclude: list[str]) -> list[str]:
    """Resolve domain/entity-id subscriptions to concrete entity ids."""
    from homeassistant.helpers.entity_registry import (  # function-local: purity guard
        async_get as async_get_entity_registry,
    )

    is_noise = registry_is_noise(async_get_entity_registry(hass))
    return Subscriptions(specs, exclude).expand(hass.states.async_entity_ids(), is_noise)


def _log_run(runtime: Phil9000Runtime, level: str, message: str) -> None:
    """Record one analysis-log line: system log, panel ring buffer, live push.

    Entries newest-last, capped at ANALYSIS_LOG_LIMIT. The file write happens
    once per run (see async_run_analysis) — a run is rare and short, and a
    single awaited save avoids racing executor writes over the file.

    Each entry carries ``running`` — whether a run is still in flight after
    this event — so the panel can show/hide its "Analysis running…" status
    from the live pushes alone.
    """
    line = "PHIL9000 analysis: %s"
    (_LOGGER.error if level == "error" else _LOGGER.info)(line, message)
    entry = {
        "at": datetime.now(UTC).isoformat(),
        "level": level,
        "message": message,
        "running": runtime.analysis_running,
    }
    runtime.analysis_log.append(entry)
    del runtime.analysis_log[:-ANALYSIS_LOG_LIMIT]
    for subscriber in list(runtime.analysis_log_subscribers):
        subscriber(dict(entry))


async def _async_persist_log(hass: HomeAssistant, runtime: Phil9000Runtime) -> None:
    """Write the analysis log file; a log write must never sink a run."""
    if runtime.analysis_log_store is None:
        return
    try:
        await hass.async_add_executor_job(
            runtime.analysis_log_store.save, list(runtime.analysis_log)
        )
    except OSError:
        _LOGGER.warning("PHIL9000 could not persist the analysis log", exc_info=True)


async def async_run_analysis(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    *,
    history_provider: HistoryProvider | None = None,
    agent_call: AgentCall | None = None,
    notify: bool = True,
    trigger: str = "manual",
) -> dict[str, list[str]]:
    """One analysis pass: history → prompt → agent → refined + new candidates.

    Candidates are refined in place (the engine keeps their ids, counters and
    any user-set name); new patterns enter as candidates. Confirmed and
    dismissed behaviours are never touched (enforced by the parser). Returns
    a summary ``{"refined": [names], "new": [names]}``; raises
    AnalysisUnavailableError when the run cannot proceed. Each outcome is
    also recorded in the panel's analysis log (``trigger`` says who started
    it: "manual", "service" or "nightly").
    """
    if not ai_enabled(entry):
        raise AnalysisUnavailableError(
            "AI is disabled in PHIL9000's settings — enable it to run analysis"
        )
    if runtime.analysis_running:
        _log_run(runtime, "error", "Skipped: another analysis run is already in progress")
        await _async_persist_log(hass, runtime)  # the run path never saves for us
        raise AnalysisUnavailableError("a PHIL9000 analysis run is already in progress")
    runtime.analysis_running = True
    started = time.monotonic()
    _log_run(runtime, "info", f"Run started ({trigger})")
    try:
        try:
            summary = await _async_analysis_pass(
                hass, entry, runtime, history_provider, agent_call, notify
            )
        except AnalysisUnavailableError as err:
            # Terminal lines log the post-event state, so the "Finished"/"Run
            # failed" entries carry running=False (the finally below re-clears
            # idempotently).
            runtime.analysis_running = False
            _log_run(runtime, "error", f"Run failed: {err}")
            raise
        except Exception as err:  # noqa: BLE001 — log, then let HA surface it
            runtime.analysis_running = False
            _log_run(runtime, "error", f"Run failed: {type(err).__name__}: {err}")
            raise
        details: list[str] = []
        if summary["refined"]:
            details.append(f"refined {', '.join(summary['refined'])}")
        if summary["new"]:
            details.append(f"proposed {', '.join(summary['new'])}")
        outcome = "; ".join(details) if details else "no new convincing patterns"
        runtime.analysis_running = False
        _log_run(runtime, "info", f"Finished in {time.monotonic() - started:.0f}s — {outcome}")
        return summary
    finally:
        runtime.analysis_running = False
        await _async_persist_log(hass, runtime)


def _analysis_whitelist(
    runtime: Phil9000Runtime,
    hass: HomeAssistant,
    events_by_entity: dict[str, list[Any]],
    existing: list[Behaviour],
) -> set[str]:
    """Entities an analysis reply may reference: observed, in the history, or
    already part of a known behaviour.

    The Recorded proposal flow refuses entities nobody demonstrated; the
    nightly equivalent is "not in what the model was actually shown". A
    hallucinated ``light.hallway`` appears in neither the observed set nor
    the history digest, so it drops — while patterns that legitimately keep
    their entities (an entity muted after being learned, a candidate the
    model restates faithfully) stay updatable.
    """
    allowed = set(_observed_entities(runtime, hass))
    allowed |= set(events_by_entity)
    for behaviour in existing:
        allowed |= {step.entity_id for step in behaviour.steps}
        allowed |= {action.entity_id for action in behaviour.actions if action.entity_id}
    return allowed


def _created_learned(runtime: Phil9000Runtime) -> list[Behaviour]:
    """Pseudo-behaviours for learned automations that already exist in HA.

    A created learned row left the engine for Home Assistant to run, but
    the nightly must still know its pattern: rebuilt as CONFIRMED rows they
    take part in the prompt's "known" list and every parser guardrail —
    never updated, never re-proposed — exactly like engine-confirmed rows.
    """
    rows: list[Behaviour] = []
    for record in runtime.native_automations:
        demo = record.demo
        if demo.get("kind") != "pattern" or not isinstance(demo.get("pattern"), dict):
            continue
        try:
            behaviour = Behaviour.from_dict(demo["pattern"])
        except (KeyError, TypeError, ValueError):
            continue
        behaviour.status = BehaviourStatus.CONFIRMED
        rows.append(behaviour)
    return rows


async def _async_analysis_pass(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    history_provider: HistoryProvider | None,
    agent_call: AgentCall | None,
    notify: bool,
) -> dict[str, list[str]]:
    specs = list(entry.data.get(CONF_ENTITIES, []))
    exclude = list(entry.data.get(CONF_EXCLUDE_ENTITIES, []))
    days = int(entry.options.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS))
    provider = history_provider or (
        lambda: async_collect_history(hass, _expand_specs(hass, specs, exclude), days)
    )
    call = agent_call or async_call_agent

    events_by_entity = await provider()
    # Button/remote presses never reach the states recorder, so the ring is
    # their only history; fold it in and the model sees "the user pressed X"
    # like any other signal. Ring rows *replace* recorder rows for the same
    # entities (the recorder under-reports repeat presses — see activity.py).
    presses = ring_history(
        runtime.event_rows,
        datetime.now(UTC) - timedelta(days=days),
        lambda entity_id: runtime.subscriptions.matches(entity_id, runtime.is_noise),
    )
    for entity_id, rows in presses.items():
        events_by_entity[entity_id] = sorted(rows)
    if not any(events_by_entity.values()):
        raise AnalysisUnavailableError("no recorded history for the observed entities yet")

    existing = list(runtime.engine.behaviours.values()) + _created_learned(runtime)
    total_events = sum(len(rows) for rows in events_by_entity.values())
    live_entities = sum(1 for rows in events_by_entity.values() if rows)
    known = "behaviour" if len(existing) == 1 else "behaviours"
    _log_run(
        runtime,
        "info",
        f"Collected {total_events} state changes from {live_entities} entities"
        + (
            f" (incl. {sum(len(rows) for rows in presses.values())} button presses)"
            if presses
            else ""
        )
        + f", {days}-day window, {len(existing)} known {known}",
    )
    prompt = build_prompt(
        summarise_history(events_by_entity),
        existing,
        (entry.options.get(OPTION_CUSTOM_PROMPT) or "").strip() or None,
    )
    agent_id = entry.options.get(OPTION_AGENT_ID)
    _log_run(
        runtime,
        "info",
        f"Sending the summary ({len(prompt) // 1000}k chars) to "
        f"{agent_id or 'the default conversation agent'} — "
        "LLM analysis can take a few minutes; results appear here when it replies",
    )
    try:
        reply = await _call_agent_with_json_repair(runtime, hass, agent_id, prompt, call)
    except Exception as err:  # noqa: BLE001 — surface as a friendly service error
        raise AnalysisUnavailableError(f"conversation agent call failed: {err}") from err

    # A reply that isn't JSON at all is an agent problem (wrong model,
    # error speech, a reasoning model whose content was starved by a small
    # max-tokens) — reporting it as "no new convincing patterns" hides the
    # misconfiguration, so fail the run with the evidence instead.
    if not reply.strip():
        raise AnalysisUnavailableError(
            "conversation agent returned an empty reply — check the agent's "
            "model and max-tokens settings (a reasoning model can spend its "
            "whole output budget on hidden thinking and leave no content)"
        )
    if extract_reply_json(reply) is None:
        head = " ".join(reply.split())[:160]
        raise AnalysisUnavailableError(
            f"the conversation agent's reply was not JSON (starts: “{head}”) — "
            "check the agent's model and max-tokens settings"
        )

    result = parse_analysis_reply(
        reply,
        existing,
        allowed_entities=_analysis_whitelist(runtime, hass, events_by_entity, existing),
    )
    # Guardrail drops are visible: a run that silently eats everything the
    # model proposed is indistinguishable from a model that proposed nothing.
    for name, reason in result.dropped:
        _log_run(runtime, "info", f"Dropped candidate '{name}': {reason}")
    if not result.refined and not result.new:
        head = " ".join(reply.split())[:150]
        _log_run(runtime, "info", f"Empty result — reply head: “{head}”")
    if result.refined or result.new:
        for behaviour in result.new:
            runtime.engine.add_behaviour(behaviour)
        # Refinements rewrite steps of existing behaviours (possibly onto
        # new entities), so the engine's step-entity index must be rebuilt.
        runtime.engine.rebuild_index()
        await hass.async_add_executor_job(
            runtime.store.save, list(runtime.engine.behaviours.values())
        )

    parts: list[str] = []
    if result.refined:
        parts.append(f"Refined {len(result.refined)} candidate(s): {_names(result.refined)}")
    if result.new:
        parts.append(f"Proposed {len(result.new)} new candidate behaviour(s): {_names(result.new)}")
    message = " · ".join(parts) if parts else "No new convincing patterns this time."
    if notify:
        await async_notify(hass, entry, "PHIL9000 pattern analysis", message)
    return {
        "refined": [b.name for b in result.refined],
        "new": [b.name for b in result.new],
    }


def _names(behaviours: list[Any]) -> str:
    return ", ".join(b.name for b in behaviours)


# -- recording proposal (the Record flow's LLM step) --------------------------


def _observed_entities(runtime: Phil9000Runtime, hass: HomeAssistant) -> set[str]:
    """The concrete entities the household observes — the proposal whitelist."""
    return set(runtime.subscriptions.expand(hass.states.async_entity_ids(), runtime.is_noise))


async def async_run_recording_pass(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    *,
    message: str | None = None,
    agent_call: AgentCall | None = None,
) -> dict[str, Any]:
    """One LLM turn over the recorded demonstration → a staged NATIVE proposal.

    The migration runs recordings onto Home Assistant's own automation
    platform (docs/native-automations-migration.md): the reply is
    automation YAML, validated against the household whitelist (entities
    observed/recorded; template references included) and checked for real
    services, then staged on the recording session for the panel to show.
    NOTHING is written to Home Assistant at this stage — Create
    automation (record_save) is the gate that applies it through the
    writer. A reply that is not YAML, or that fails the whitelist, gets
    one repair retry with the failure stated; a second failure fails the
    run loudly with the evidence. ``message`` (the legacy in-card refine)
    is not supported for native proposals yet — the staged proposal is
    replaced by re-proposing with updated notes instead.
    """
    if not ai_enabled(entry):
        raise AnalysisUnavailableError(
            "AI is disabled in PHIL9000's settings — enable it to use Propose"
        )
    session = runtime.recording
    if runtime.analysis_running:
        raise AnalysisUnavailableError("a PHIL9000 LLM run is already in progress")

    # Refines edit the STAGED native proposal when one exists; without one the
    # message has nowhere to land (fresh recordings go through Propose first).
    anchor: dict[str, Any] | None = None
    automation_id = ""
    name = description = ""
    if message is not None:
        if not isinstance(session.proposal, dict) or not session.proposal.get("native"):
            raise AnalysisUnavailableError(
                "no native proposal staged to refine — press Propose automation first"
            )
        anchor = dict(session.proposal.get("config") or {})
        automation_id = str(session.proposal.get("automation_id") or "")
        name = str(session.proposal.get("name") or "")
        description = str(session.proposal.get("description") or "")
    else:
        if not session.triggers:
            raise AnalysisUnavailableError(
                "record at least one trigger before asking for a proposal"
            )
        if not session.actions and not session.notes.strip():
            raise AnalysisUnavailableError(
                "record an action (or add notes describing one) before asking for a proposal"
            )

    allowed = set(_observed_entities(runtime, hass))
    # The demonstration's own entities are always in the whitelist: they were
    # observed to record them (and the panel can propose right after a state
    # machine restart, before HA republishes every state).
    allowed.update(item.entity_id for item in session.triggers)
    allowed.update(item.entity_id for item in session.actions)
    if anchor is not None:
        allowed.update(automation_entities(anchor))
    prompt = (
        build_native_refine_prompt(anchor, message=str(message), allowed_entities=allowed)
        if anchor is not None
        else build_native_recording_prompt(session, allowed_entities=allowed)
    )
    agent_id = entry.options.get(OPTION_AGENT_ID)
    runtime.analysis_running = True
    started = time.monotonic()
    kind = "refine" if message is not None else "proposal"
    _log_run(runtime, "info", f"Recording {kind} started (native)")
    try:
        _log_run(
            runtime,
            "info",
            f"Sending the demonstration ({len(prompt)} chars) to "
            f"{agent_id or 'the default conversation agent'} — a proposal can "
            "take a minute or two",
        )
        call = agent_call or async_call_agent
        try:
            reply = await call(hass, agent_id, prompt)
        except AnalysisUnavailableError:
            raise
        except Exception as err:  # noqa: BLE001 — surface as a friendly error
            raise AnalysisUnavailableError(f"agent call failed: {err}") from err

        config = extract_automation_yaml(reply)
        if config is None:
            _log_run(
                runtime, "info", "The reply was not automation YAML — asking again (one retry)"
            )
            repair = (
                f"{prompt}\n\n"
                "IMPORTANT: your previous reply was not valid automation YAML. Reply with "
                "ONLY one Home Assistant automation as YAML — a single mapping with "
                "`triggers` and `actions`, no prose, no analysis.\n\n"
                f"Previous reply:\n{reply.strip()[:800]}"
            )
            reply = await call(hass, agent_id, repair)
            config = extract_automation_yaml(reply)
        if config is None:
            head = " ".join(reply.split())[:160]
            raise AnalysisUnavailableError(
                f"the agent reply was not automation YAML (starts: “{head}”) — "
                "check the agent's model and max-tokens settings"
            )

        report = validate_native_automation(
            config,
            allowed_entities=allowed,
            service_exists=lambda domain, service: hass.services.has_service(domain, service),
        )
        for warning in report.warnings:
            _log_run(runtime, "info", f"Recording proposal: {warning}")
        if not report.ok:
            detail = "; ".join(report.errors[:3])
            _log_run(runtime, "info", f"Recording proposal refused: {detail} — asking again")
            repair = (
                f"{prompt}\n\n"
                "IMPORTANT: your previous automation was refused: "
                f"{detail}. Write it again with ONLY the demonstrated entities "
                "and the suggested service calls.\n\n"
                f"Previous reply:\n{reply.strip()[:800]}"
            )
            reply = await call(hass, agent_id, repair)
            config = extract_automation_yaml(reply)
            if config is None:
                head = " ".join(reply.split())[:160]
                raise AnalysisUnavailableError(
                    f"the agent reply was not automation YAML (starts: “{head}”)"
                )
            report = validate_native_automation(
                config,
                allowed_entities=allowed,
                service_exists=lambda domain, service: hass.services.has_service(domain, service),
            )
            if not report.ok:
                raise AnalysisUnavailableError(
                    "the automation was refused twice: "
                    + "; ".join(report.errors[:3])
                    + " — teaching stops there rather than creating something "
                    "PHIL9000 cannot vouch for"
                )

        name = str(config.pop("alias", "")).strip() or (
            name or suggest_native_name(report.config) or "Recorded routine"
        )
        description = str(config.pop("description", "")).strip() or description
        proposal_id = (
            automation_id
            if anchor is not None and automation_id
            else f"{BEHAVIOUR_ID_PREFIX}{uuid.uuid4().hex[:12]}"
        )
        summary = summarise_automation(report.config)
        staged = {
            "native": True,
            "automation_id": proposal_id,
            "name": name[:120],
            "description": description[:500],
            "config": report.config,
            "summary": summary,
            "yaml": yaml.safe_dump(report.config, allow_unicode=True, sort_keys=False),
        }
        session.proposal = staged
        session.proposal_id = proposal_id
        runtime.analysis_running = False
        for line in summary[:6]:
            _log_run(runtime, "info", f"Staged: {line}")
        _log_run(
            runtime,
            "info",
            f"Recording {kind} finished in {time.monotonic() - started:.0f}s — staged "
            f"“{name}” for Create (nothing written to Home Assistant yet)",
        )
        return staged
    except AnalysisUnavailableError as err:
        runtime.analysis_running = False
        _log_run(runtime, "error", f"Recording proposal failed: {err}")
        raise
    except Exception as err:  # noqa: BLE001 — log, then let the caller surface it
        runtime.analysis_running = False
        _log_run(runtime, "error", f"Recording proposal failed: {type(err).__name__}: {err}")
        raise
    finally:
        runtime.analysis_running = False
        await _async_persist_log(hass, runtime)
        await runtime.async_persist_recording(hass)


async def async_run_native_refine(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    automation_id: str,
    message: str,
    agent_call: AgentCall | None = None,
) -> dict[str, Any]:
    """Stage the user's wording as a pending revision of a NATIVE automation.

    The created automation is fetched from automations.yaml (HA's storage) —
    the file's item plays the role the demonstration's proposal played: the
    model edits it, the reply is validated and parked on the recording
    session, and record_save applies it to the SAME id (Create automation
    overwrites — the live automation runs unchanged until then). Everything
    about the flow (logging, single-flight, [actual: …]-style grounding via
    summaries) matches the other passes.
    """
    if not ai_enabled(entry):
        raise AnalysisUnavailableError(
            "AI is disabled in PHIL9000's settings — enable it to use Refine"
        )
    message = message.strip()
    if not message:
        raise AnalysisUnavailableError("type what to change first")
    if runtime.analysis_running:
        raise AnalysisUnavailableError("a PHIL9000 LLM run is already in progress")

    from homeassistant.core import StateMachine  # function-local: typing nudge

    from custom_components.phil9000.automation_writer import async_get_item

    _ = StateMachine
    record = next(
        (r for r in runtime.native_automations if r.id == automation_id),
        None,
    )
    if record is None:
        raise AnalysisUnavailableError(f"no automation {automation_id} to refine")
    current = async_get_item(hass, automation_id)
    if current is None:
        raise AnalysisUnavailableError(
            f"automation {automation_id} is no longer in Home Assistant "
            "(deleted or disabled there) — nothing to refine"
        )

    session = runtime.recording
    holds_work = (
        session.mode is not None
        or session.triggers
        or session.actions
        or bool(session.notes.strip())
        or bool(session.conversation)
        or (
            isinstance(session.proposal, dict)
            and session.proposal.get("native")
            and session.proposal.get("automation_id") != automation_id
        )
        or (
            isinstance(session.proposal, dict)
            and not session.proposal.get("native")
            and session.proposal is not None
        )
    )
    if holds_work:
        raise AnalysisUnavailableError(
            "the recording card already holds work — create or discard it first"
        )

    allowed = set(_observed_entities(runtime, hass))
    allowed |= set(record.demo.get("entities") or ())
    allowed |= automation_entities(current)
    allowed.add(automation_id and "")  # normalise set
    allowed.discard("")

    prompt = build_native_refine_prompt(current, message=message, allowed_entities=allowed)
    agent_id = entry.options.get(OPTION_AGENT_ID)
    runtime.analysis_running = True
    started = time.monotonic()
    _log_run(runtime, "info", f"Refining native automation “{record.name}” ({automation_id})")
    try:
        _log_run(
            runtime,
            "info",
            f"Sending the change request ({len(prompt)} chars) to "
            f"{agent_id or 'the default conversation agent'} — a refine can "
            "take a minute or two",
        )
        call = agent_call or async_call_agent
        try:
            reply = await call(hass, agent_id, prompt)
        except AnalysisUnavailableError:
            raise
        except Exception as err:  # noqa: BLE001 — surface as a friendly error
            raise AnalysisUnavailableError(f"agent call failed: {err}") from err

        config = extract_automation_yaml(reply)
        if config is None:
            _log_run(runtime, "info", "The reply was not automation YAML — asking again")
            repair = (
                f"{prompt}\n\n"
                "IMPORTANT: your previous reply was not valid automation YAML. Reply with "
                "ONLY one Home Assistant automation as YAML.\n\n"
                f"Previous reply:\n{reply.strip()[:800]}"
            )
            reply = await call(hass, agent_id, repair)
            config = extract_automation_yaml(reply)
        if config is None:
            head = " ".join(reply.split())[:160]
            raise AnalysisUnavailableError(
                f"the agent reply was not automation YAML (starts: “{head}”) — "
                "check the agent's model and max-tokens settings"
            )
        report = validate_native_automation(
            config,
            allowed_entities=allowed,
            service_exists=lambda domain, service: hass.services.has_service(domain, service),
        )
        for warning in report.warnings:
            _log_run(runtime, "info", f"Refine: {warning}")
        if not report.ok:
            raise AnalysisUnavailableError(
                "the revised automation was refused: " + "; ".join(report.errors[:3])
            )

        # Park on the session — the live automation is never touched here:
        # only Create automation (record_save) applies the revision.
        staged = {
            "native": True,
            "automation_id": automation_id,
            "name": record.name,
            "description": record.description,
            "config": report.config,
            "summary": summarise_automation(report.config),
            "yaml": yaml.safe_dump(report.config, allow_unicode=True, sort_keys=False),
        }
        session.proposal = staged
        session.proposal_id = automation_id
        await runtime.async_persist_recording(hass)
        runtime.analysis_running = False
        _log_run(
            runtime,
            "info",
            f"Refine staged for Create in {time.monotonic() - started:.0f}s "
            "(the automation runs unchanged until Create)",
        )
        return staged
    except AnalysisUnavailableError as err:
        runtime.analysis_running = False
        _log_run(runtime, "error", f"Refine failed: {err}")
        raise
    except Exception as err:  # noqa: BLE001 — log, then let the caller surface it
        runtime.analysis_running = False
        _log_run(runtime, "error", f"Refine failed: {type(err).__name__}: {err}")
        raise
    finally:
        runtime.analysis_running = False
        await _async_persist_log(hass, runtime)


async def async_run_behaviour_refine(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    behaviour_id: str,
    message: str,
    agent_call: AgentCall | None = None,
) -> str:
    """Stage the user's wording as a pending revision of a created automation.

    Confirming a recording clears the session, so the behaviour's own
    definition is both the context (shown to the model) and the guardrail
    (the reply's steps may only use its step entities). The revision is NOT
    applied to the live automation — a confirmed automation only changes
    when the user confirms, so the revised definition is parked on the
    recording session (``proposal`` + ``proposal_id`` pointing at the
    behaviour), where the recording card shows it: Create automation
    applies it, Discard throws it away. Identity, status, occurrences and
    the user's rename survive the apply. Returns the model's reply line.
    """
    if not ai_enabled(entry):
        raise AnalysisUnavailableError(
            "AI is disabled in PHIL9000's settings — enable it to use Refine"
        )
    message = message.strip()
    if not message:
        raise AnalysisUnavailableError("type what to change first")
    if runtime.analysis_running:
        raise AnalysisUnavailableError("a PHIL9000 LLM run is already in progress")
    behaviour = runtime.engine.behaviours.get(behaviour_id)
    if behaviour is None:
        raise AnalysisUnavailableError(f"no behaviour {behaviour_id} to refine")
    if not behaviour_id.startswith(BEHAVIOUR_ID_PREFIX):
        raise AnalysisUnavailableError(
            "only recorded automations can be refined this way — nightly "
            "candidates are refined through their analysis runs"
        )
    session = runtime.recording
    holds_work = (
        session.mode is not None
        or session.triggers
        or session.actions
        or bool(session.notes.strip())
        or bool(session.conversation)
        or (session.proposal is not None and session.proposal_id != behaviour_id)
    )
    if holds_work:
        raise AnalysisUnavailableError(
            "the recording card already holds work — create or discard it first"
        )
    runtime.analysis_running = True
    started = time.monotonic()
    _log_run(runtime, "info", f"Refining recorded automation “{behaviour.name}” ({behaviour_id})")
    try:
        prompt = build_behaviour_refine_prompt(behaviour, message)
        agent_id = entry.options.get(OPTION_AGENT_ID)
        _log_run(
            runtime,
            "info",
            f"Sending the change request ({len(prompt)} chars) to "
            f"{agent_id or 'the default conversation agent'} — a refine can "
            "take a minute or two",
        )
        call = agent_call or async_call_agent
        try:
            reply = await _call_agent_with_json_repair(runtime, hass, agent_id, prompt, call)
        except AnalysisUnavailableError:
            raise
        except Exception as err:  # noqa: BLE001 — surface as a friendly error
            raise AnalysisUnavailableError(f"agent call failed: {err}") from err
        result = parse_automation_reply(reply, refine_session_from_behaviour(behaviour))
        if result is None:
            head = " ".join(reply.split())[:160]
            raise AnalysisUnavailableError(
                f"the agent reply was not JSON (starts: “{head}”) — check the agent's "
                "model and max-tokens settings"
            )
        for what, why in result.dropped:
            _log_run(runtime, "info", f"Refine: dropped {what}: {why}")
        for warning in result.warnings:
            _log_run(runtime, "info", f"Refine: {warning}")
        if result.proposal is None:
            raise AnalysisUnavailableError(
                "the refined automation kept none of the existing steps — try rewording the request"
            )
        # Park on the session — the live automation is never touched here:
        # only Create automation (record_save) applies the revision.
        session.proposal = result.proposal
        session.proposal_id = behaviour_id
        await runtime.async_persist_recording(hass)
        reply_line = str(result.proposal.get("reply") or "").strip()
        # Terminal lines log the post-event state: running must be False in
        # this final entry, or the panel's live status (the banner) sticks
        # after a staged refine.
        runtime.analysis_running = False
        _log_run(
            runtime,
            "info",
            f"Refine staged for Create in {time.monotonic() - started:.0f}s "
            "(the automation runs unchanged until Create)"
            + (f" — “{reply_line}”" if reply_line else ""),
        )
        return reply_line
    except AnalysisUnavailableError as err:
        _log_run(runtime, "error", f"Refine failed: {err}")
        raise
    except Exception as err:  # noqa: BLE001 — log, then let the caller surface it
        _log_run(runtime, "error", f"Refine failed: {type(err).__name__}: {err}")
        raise
    finally:
        runtime.analysis_running = False
        await _async_persist_log(hass, runtime)
