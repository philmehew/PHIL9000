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
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import yaml

from .activity import DEFAULT_LIMIT, dedupe_activity, ring_history
from .analyser import (
    DEFAULT_LOOKBACK_DAYS,
    build_prompt,
    evidence_trigger_key,
    extract_reply_json,
    parse_analysis_reply,
    summarise_history,
)
from .automation_validate import (
    automation_entities,
    report_tolerates_placeholder,
    validate_native_automation,
)
from .const import (
    AGENT_TUNING_HINT,
    ANALYSIS_LOG_LIMIT,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    OPTION_AGENT_ID,
    OPTION_AI_ENABLED,
    OPTION_ANALYSIS_DAYS,
    OPTION_CUSTOM_PROMPT,
    RECORDED_ROUTINE_FALLBACK,
    REPLY_HEAD_LIMIT,
    truncate_description,
    truncate_name,
)
from .learned import allowed_entities_for as learned_allowed_entities_for
from .models import Behaviour, BehaviourStatus
from .notifier import async_notify
from .proposal import pattern_evidence_from_recording_demo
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
from .support import AGING_DISMISS_RUNS
from .support import audit as run_support_audit
from .support import created_feedback as run_created_feedback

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


class AuthoringError(ValueError):
    """A proposal's automation could not be authored.

    Distinct from :class:`AnalysisUnavailableError` (the agent is down) and
    from ``learned.LearnedCreateError`` (the pattern cannot compile): this is
    the authoring seam's own, user-presentable failure, raised when even the
    deterministic build has nothing valid to produce.
    """


# A hung conversation agent must not hold the in-flight guard until restart.
AGENT_TIMEOUT_SECONDS = 600


def _repair_prompt(*, prompt: str, failure: str, retry: str, previous: str) -> str:
    """A retry message: the FULL original brief, the failure stated plainly,
    and the previous reply. Restating the whole instructions (not just the
    broken tail) is what lets a truncated answer re-derive correctly.
    """
    return f"{prompt}\n\nIMPORTANT: {failure}. {retry}\n\nPrevious reply:\n{previous.strip()[:800]}"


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


def _staged_native_proposal(
    *,
    automation_id: str,
    name: str,
    description: str,
    config: dict[str, Any],
    name_defaulted: bool = False,
) -> dict[str, Any]:
    """One proposal dict for every route that parks a native automation on
    the recording session (proposal pass, native refine): the same keys,
    the same caps and the same YAML rendering, so a card cannot see one
    route's shape and another's.

    ``name_defaulted`` marks a name nobody chose (no model alias, nothing
    seeded from a prior stage). Create may derive a better name for those;
    an explicitly chosen name is never re-derived, even when it happens to
    read like the placeholder (review #8 F5).
    """
    return {
        "native": True,
        "automation_id": automation_id,
        "name": truncate_name(name),
        "name_defaulted": name_defaulted,
        "description": truncate_description(description),
        "config": config,
        "summary": summarise_automation(config),
        "yaml": yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
    }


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


def _expand_specs(hass: HomeAssistant, specs: list[str], exclude: list[str]) -> list[str]:
    """Resolve domain/entity-id subscriptions to concrete entity ids."""
    from homeassistant.helpers.entity_registry import (  # function-local: purity guard
        async_get as async_get_entity_registry,
    )

    is_noise = registry_is_noise(async_get_entity_registry(hass))
    return Subscriptions(specs, exclude).expand(hass.states.async_entity_ids(), is_noise)


def log_run(runtime: Phil9000Runtime, level: str, message: str) -> None:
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
        # Review #4 (hm): a dead websocket connection must not kill the run
        # halfway through (the activity/recording pushes guard the same way).
        try:
            subscriber(dict(entry))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("PHIL9000 analysis-log subscriber failed", exc_info=True)


class _LlmPass:
    """Handle yielded by :func:`llm_pass`; its ``finish`` emits the terminal line."""

    def __init__(self, runtime: Phil9000Runtime, error_prefix: str, started_at: float) -> None:
        self._runtime = runtime
        self.error_prefix = error_prefix
        self.started_at = started_at
        self.finished = False

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    def finish(self, message: str, *, level: str = "info") -> None:
        # Clear the in-flight flag BEFORE the terminal log, so the last
        # live-pushed entry carries running:False — otherwise the panel's
        # "running…" banner sticks forever (finding 4).
        self._runtime.analysis_running = False
        self.finished = True
        log_run(self._runtime, level, message)


@asynccontextmanager
async def llm_pass(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    *,
    error_prefix: str,
    started: str,
) -> AsyncIterator[_LlmPass]:
    """One LLM pass's shared lifecycle, so finding 4's invariant holds by
    construction.

    Refuses re-entry, sets the running flag, logs ``started``, and — whatever
    the body does — guarantees exactly ONE terminal log line with the flag
    already cleared, then persists the analysis log. Recording mutations
    persist INSIDE the staging block (under runtime.recording_command()),
    never from here: review #5 F2 — persisting after the command lock is
    released lets a panel command mutate the session while this executor
    write serialises it, a torn snapshot landing on disk. The body runs
    with a :class:`_LlmPass` handle and calls
    ``run.finish(message)`` for its own success line (an unremarkable pass that
    forgets gets a default "Finished in Ns"). No error path can log while the
    flag is still set: that ordering used to live in every pass's ``except`` and
    broke in exactly one of them.
    """
    if runtime.analysis_running:
        raise AnalysisUnavailableError("a PHIL9000 LLM run is already in progress")
    runtime.analysis_running = True
    run = _LlmPass(runtime, error_prefix, time.monotonic())
    log_run(runtime, "info", started)
    try:
        yield run
    except AnalysisUnavailableError as err:
        if not run.finished:
            run.finish(f"{error_prefix}: {err}", level="error")
        raise
    except Exception as err:  # noqa: BLE001 — log, then let the caller surface it
        run.finish(f"{error_prefix}: {type(err).__name__}: {err}", level="error")
        raise
    else:
        if not run.finished:
            run.finish(f"Finished in {run.elapsed:.0f}s")
    finally:
        runtime.analysis_running = False
        await runtime.async_persist_analysis_log(hass)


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
        # The nightly pass logs its skip before persisting: a scheduled run
        # must leave a trace even when nothing else executes (the harness's
        # generic guard raises before the try block, so it cannot).
        log_run(runtime, "error", "Skipped: another analysis run is already in progress")
        await runtime.async_persist_analysis_log(hass)  # the run path never saves for us
        raise AnalysisUnavailableError("a PHIL9000 analysis run is already in progress")

    async with llm_pass(
        hass, runtime, error_prefix="Run failed", started=f"Run started ({trigger})"
    ) as run:
        summary = await _async_analysis_pass(
            hass, entry, runtime, history_provider, agent_call, notify
        )
        details: list[str] = []
        if summary["refined"]:
            details.append(f"refined {', '.join(summary['refined'])}")
        if summary["new"]:
            details.append(f"proposed {', '.join(summary['new'])}")
        outcome = "; ".join(details) if details else "no new convincing patterns"
        run.finish(f"Finished in {run.elapsed:.0f}s — {outcome}")
        return summary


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
    allowed = set(runtime.observed_entities(hass))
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
        demo = record.demo_dict  # the safe-read property (review #7, rule 2)
        if demo.get("kind") != "pattern" or not isinstance(demo.get("pattern"), dict):
            continue
        try:
            behaviour = Behaviour.from_dict(demo["pattern"])
        except (KeyError, TypeError, ValueError):
            # Review #4 (hm): a corrupt stored pattern must not count as
            # known — but say so, or the nightly silently forgets rows.
            _LOGGER.warning(
                "PHIL9000 could not read the stored pattern for automation %r;"
                " it will not be recognised as already created",
                record.id,
                exc_info=True,
            )
            continue
        behaviour.status = BehaviourStatus.CONFIRMED
        rows.append(behaviour)
    return rows


def _reserved_trigger_keys(runtime: Phil9000Runtime) -> set[str]:
    """Chains already realised as recorded automations.

    Cross-origin parity (decision E2): the nightly must not re-propose a chain
    the household already taught by demonstration — Home Assistant runs it.
    Schedule-agnostic, so the match survives the model's differing window guesses.
    """
    keys: set[str] = set()
    for record in runtime.native_automations:
        evidence = pattern_evidence_from_recording_demo(record.demo_dict)
        if evidence is not None:
            keys.add(evidence_trigger_key(evidence))
    return keys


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
    log_run(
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
    log_run(
        runtime,
        "info",
        f"Sending the summary ({len(prompt) // 1000}k chars) to "
        f"{agent_id or 'the default conversation agent'} — "
        "LLM analysis can take a few minutes; results appear here when it replies",
    )
    # Transport failures arrive already friendly from _ask_agent inside.
    reply = await _call_agent_with_json_repair(runtime, hass, agent_id, prompt, call)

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
        head = _reply_head(reply)
        raise AnalysisUnavailableError(
            f"the conversation agent's reply was not JSON (starts: “{head}”) — " + AGENT_TUNING_HINT
        )

    allowed = _analysis_whitelist(runtime, hass, events_by_entity, existing)
    result = parse_analysis_reply(
        reply,
        existing,
        allowed_entities=allowed,
        reserved_trigger_keys=_reserved_trigger_keys(runtime),
    )
    # On-demand authoring (plan E4): the nightly is a DISCOVERER only — it
    # stores the patterns it found (and the refinements it accepted) as
    # evidence, with no automation draft. A candidate becomes a proposed
    # automation only when the user presses ✨ Propose, exactly as a recorded
    # demonstration is proposed on demand. The parser above already dropped
    # hallucinated entities and malformed steps (logged below).

    # The support audit (plan E5/E6): replay every pattern against the history
    # just collected and drop phantoms the model invented. A brand-new pattern
    # the history never shows (occurrences 0) is dropped so it never reaches the
    # panel; a stored candidate that stopped recurring ages out through
    # ``empty_runs`` and auto-dismisses after AGING_DISMISS_RUNS empty nights.
    # Survivors get their occurrences/confidence set to the audited count (what
    # the card shows) and an under-covering time window rewritten to the cluster.
    stored_candidates = [
        b for b in runtime.engine.behaviours.values() if b.status is BehaviourStatus.CANDIDATE
    ]
    support_run = run_support_audit(
        fresh=result.new,
        stored_candidates=stored_candidates,
        history=events_by_entity,
        window_days=days,
        aging_limit=AGING_DISMISS_RUNS,
    )
    result.new = support_run.accepted_new
    result.dropped.extend(support_run.dropped_new)
    # A refined row can age out the same night it was touched; don't report it
    # as refined if the audit just dismissed it.
    dismissed_ids = {b.id for b in support_run.dismissed}
    if dismissed_ids:
        result.refined = [b for b in result.refined if b.id not in dismissed_ids]

    # Guardrail drops are visible: a run that silently eats everything the
    # model proposed is indistinguishable from a model that proposed nothing.
    for name, reason in result.dropped:
        log_run(runtime, "info", f"Dropped candidate '{name}': {reason}")
    for line in support_run.log:
        log_run(runtime, "info", line)

    if (
        not result.refined
        and not result.new
        and not support_run.dismissed
        and not support_run.changed
    ):
        head = _reply_head(reply)
        log_run(runtime, "info", f"Empty result — reply head: “{head}”")
    if result.refined or result.new or support_run.dismissed or support_run.changed:
        for behaviour in result.new:
            runtime.engine.add_behaviour(behaviour)
        # Dismissals and audited occurrences are already mutated in place on the
        # engine's rows, so one save persists the whole updated store.
        await runtime.async_persist_behaviours(hass)

    # E6 created-row feedback: a learned automation whose live hit count badly
    # lags a fresh replay of its own pattern is nudged with a "press Refine"
    # note on its card — never auto-edited (HA owns the live automation). Only
    # logged when a concern newly surfaces; silently cleared once hits catch up.
    created_rows = [r for r in runtime.native_automations if r.demo_dict.get("kind") == "pattern"]
    flagged = 0
    native_changed = False
    for record, note in run_created_feedback(created_rows, events_by_entity, days):
        if note and not record.feedback:
            log_run(runtime, "info", f"“{record.name}” may be missing runs: {note}")
            flagged += 1
        if note != record.feedback:
            record.feedback = note
            native_changed = True
    if native_changed:
        await runtime.async_persist_native(hass)

    parts: list[str] = []
    if result.refined:
        parts.append(f"Refined {len(result.refined)} candidate(s): {_names(result.refined)}")
    if result.new:
        parts.append(f"Proposed {len(result.new)} new candidate behaviour(s): {_names(result.new)}")
    if support_run.dismissed:
        parts.append(f"Aged out {len(support_run.dismissed)}: {_names(support_run.dismissed)}")
    if flagged:
        parts.append(f"Flagged {flagged} learned automation(s) as possibly missing runs")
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

    allowed = set(runtime.observed_entities(hass))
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
    kind = "refine" if message is not None else "proposal"
    # Structural baseline: re-checked under the command lock before staging
    # (below), so a Create/clear/mode-flip on another connection during the
    # model turn cannot strand this result on a session that no longer holds
    # the demonstration it was built from.
    seen = session.changes
    async with llm_pass(
        hass,
        runtime,
        error_prefix="Recording proposal failed",
        started=f"Recording {kind} started (native)",
    ) as run:
        log_run(
            runtime,
            "info",
            f"Sending the demonstration ({len(prompt)} chars) to "
            f"{agent_id or 'the default conversation agent'} — a proposal can "
            "take a minute or two",
        )
        call = agent_call or async_call_agent
        reply = await _ask_agent(call, hass, agent_id, prompt)

        # The model's own raw dict behind the accepted config: the proposal
        # name is the model's alias, which the validator normalises away.
        raw: dict[str, Any] = {}

        def validate(config: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
            raw.clear()
            raw.update(config)
            report = validate_native_automation(
                config,
                allowed_entities=allowed,
                service_exists=lambda domain, service: hass.services.has_service(domain, service),
            )
            for warning in report.warnings:
                log_run(runtime, "info", f"Recording proposal: {warning}")
            if report.ok:
                return report.config, ""
            return None, "; ".join(report.errors[:3])

        config, _reply = await _negotiate_automation(
            runtime,
            reply,
            prompt=prompt,
            call=call,
            hass=hass,
            agent_id=agent_id,
            validate=validate,
            retry_hint=lambda kind: (
                _YAML_ONLY_RETRY
                if kind == "yaml"
                else "Write it again with ONLY the demonstrated entities "
                "and the suggested service calls."
            ),
            terminal=lambda kind, detail, last: AnalysisUnavailableError(
                f"the agent reply was not automation YAML (starts: “{_reply_head(last)}”) — "
                + AGENT_TUNING_HINT
                if kind == "yaml"
                else "the automation was refused twice: "
                + detail
                + " — teaching stops there rather than creating something "
                "PHIL9000 cannot vouch for"
            ),
        )

        alias = str(raw.get("alias", "")).strip()
        # A model alias is a choice, even when it reads like the placeholder;
        # only a name nobody chose and nothing seeded leaves name_defaulted
        # set, and Create derives from that marker, not from the string
        # (review #8 F5).
        name_defaulted = not alias and not name
        name = alias or name or suggest_native_name(config) or RECORDED_ROUTINE_FALLBACK
        description = str(raw.get("description", "")).strip() or description
        proposal_id = (
            automation_id
            if anchor is not None and automation_id
            else f"{BEHAVIOUR_ID_PREFIX}{uuid.uuid4().hex[:12]}"
        )
        summary = summarise_automation(config)
        staged = _staged_native_proposal(
            automation_id=proposal_id,
            name=name,
            description=description,
            config=config,
            name_defaulted=name_defaulted,
        )
        async with runtime.recording_command():
            if session.changes != seen:
                raise AnalysisUnavailableError(
                    "the recording changed while the model was thinking — nothing was "
                    "staged; try again"
                )
            session.proposal = staged
            session.proposal_id = proposal_id
            session.touch()
            # Persist under the command lock (review #5 F2): the panel's
            # own commands commit under it too, so nothing can mutate the
            # session while this write serialises it.
            await runtime.async_persist_recording(hass)
        for line in summary[:6]:
            log_run(runtime, "info", f"Staged: {line}")
        run.finish(
            f"Recording {kind} finished in {run.elapsed:.0f}s — staged "
            f"“{name}” for Create (nothing written to Home Assistant yet)"
        )
        return staged


async def _author_pattern_yaml(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    behaviour: Behaviour,
    *,
    allowed: set[str],
    agent_call: AgentCall | None,
) -> dict[str, Any]:
    """One LLM pass: pattern → automation YAML → validated config.

    Runs the shared :func:`_negotiate_automation` loop with this pass's
    validator (whitelist + placeholder tolerance) — the same loop the
    recorded passes run, so both origins author the same way and are
    bounded by the same validator. Raises :class:`AuthoringError` when the
    model still will not produce an accepted automation, so the caller
    falls back to the deterministic build loudly.
    """
    from . import authoring

    agent_id = entry.options.get(OPTION_AGENT_ID)
    call = agent_call or async_call_agent

    def service_exists(domain: str, service: str) -> bool:
        return hass.services.has_service(domain, service)

    def clean(config: dict[str, Any]) -> dict[str, Any]:
        # PHIL9000 owns id/alias/description; never let the model set them.
        for key in ("id", "alias", "description"):
            config.pop(key, None)
        return config

    def validate(config: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        report = validate_native_automation(
            clean(dict(config)), allowed_entities=allowed, service_exists=service_exists
        )
        for warning in report.warnings:
            log_run(runtime, "info", f"Author draft: {warning}")
        if report.ok:
            return report.config, ""
        # A missing placeholder notification service is not a defect of the
        # pattern (build_behaviour_draft applies the same tolerance); the
        # create gate re-validates everything against the live whitelist.
        # Return the validator's normalised config — weekday strings, no
        # id/alias, corrected mode — so the previewed draft matches what
        # Create would write.
        if report_tolerates_placeholder(report):
            return report.config, ""
        return None, "; ".join(report.errors[:3])

    prompt = authoring.build_pattern_yaml_prompt(behaviour, allowed_entities=allowed)
    reply = await _ask_agent(call, hass, agent_id, prompt)
    result, _reply = await _negotiate_automation(
        runtime,
        reply,
        prompt=prompt,
        call=call,
        hass=hass,
        agent_id=agent_id,
        validate=validate,
        retry_hint=lambda kind: (
            _YAML_ONLY_RETRY
            if kind == "yaml"
            else "Reply with ONLY one Home Assistant automation as YAML — a single "
            "mapping with `triggers` and `actions`, using only the whitelisted entities."
        ),
        terminal=lambda kind, detail, last: AuthoringError(
            "the model's reply was not automation YAML"
            if kind == "yaml"
            else (detail or "the automation was refused")
        ),
    )
    return result


async def _draft_via_switch(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    behaviour: Behaviour,
    *,
    allowed: set[str],
    mode: str | None,
    agent_call: AgentCall | None,
) -> tuple[dict[str, Any], str]:
    """Author one proposal draft through the single, origin-agnostic switch.

    This is the ONE authoring decision every site uses — the nightly draft
    gate, the on-demand learned Propose, and (through the recorded flow)
    teaching: the model writes and validates the YAML when a route is
    available, a deterministic compile runs otherwise, and a model refused
    after its repair falls back to the deterministic build **loudly**
    (``AUTHORED_FALLBACK`` plus an Analysis-log line). The caller owns the
    in-flight guard and persistence; this only decides and builds. Returns
    ``(config, authored_by)``; raises :class:`AuthoringError` when even the
    deterministic build cannot produce a valid automation.
    """
    from . import authoring, learned

    def deterministic_config() -> dict[str, Any]:
        # build_behaviour_draft already compiles + validates against the given
        # whitelist, with the placeholder-service tolerance both routes share.
        try:
            return learned.build_behaviour_draft(
                behaviour,
                allowed_entities=allowed,
                service_exists=lambda domain, service: hass.services.has_service(domain, service),
            )
        except learned.LearnedCreateError as err:
            raise AuthoringError(str(err)) from err

    if authoring.decide_authoring_mode(runtime.llm_available, mode) == authoring.AUTHORED_LLM:
        if not ai_enabled(entry):
            raise AnalysisUnavailableError(
                "AI is disabled in PHIL9000's settings — enable it to propose with the model"
            )
        try:
            config = await _author_pattern_yaml(
                hass, entry, runtime, behaviour, allowed=allowed, agent_call=agent_call
            )
            return config, authoring.AUTHORED_LLM
        except AuthoringError as err:
            log_run(
                runtime,
                "info",
                f"Model draft refused ({err}) — built from the pattern directly instead",
            )
            return deterministic_config(), authoring.AUTHORED_FALLBACK
    return deterministic_config(), authoring.AUTHORED_DETERMINISTIC


async def async_author_learned(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: Phil9000Runtime,
    behaviour: Behaviour,
    *,
    mode: str | None = None,
    agent_call: AgentCall | None = None,
) -> dict[str, Any]:
    """Author one learned candidate's automation draft on demand (plan E3/E4).

    The shared authoring switch, applied to a discovered pattern exactly as a
    recorded demonstration is authored: when an LLM route is available the
    model writes and validates the YAML (one repair retry); otherwise the
    deterministic compile runs. An LLM pass refused after its repair falls back
    to the deterministic build and **says so** — ``authored_by`` on the draft,
    a line in the Analysis log, and a warning the card shows — never silently.

    The candidate's stored ``draft`` is replaced with the result (and its
    author recorded); Create builds exactly what is previewed here. Nothing is
    written to Home Assistant at this stage.
    """
    allowed = learned_allowed_entities_for(hass, runtime, behaviour)
    async with llm_pass(
        hass,
        runtime,
        error_prefix="Authoring failed",
        started=f"Authoring a draft for “{behaviour.name}”",
    ) as run:
        config, authored_by = await _draft_via_switch(
            hass, entry, runtime, behaviour, allowed=allowed, mode=mode, agent_call=agent_call
        )
        behaviour.draft = config
        behaviour.draft_authored_by = authored_by
        await runtime.async_persist_behaviours(hass)
        run.finish(f"Draft authored in {run.elapsed:.0f}s — {authored_by}")

    return {
        "authored_by": authored_by,
        "config": config,
        "summary": summarise_automation(config),
        "yaml": yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
    }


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

    from .automation_writer import async_get_item

    record = next(
        (r for r in runtime.native_automations if r.id == automation_id),
        None,
    )
    if record is None:
        raise AnalysisUnavailableError(f"no automation {automation_id} to refine")
    current = await async_get_item(hass, automation_id)
    if current is None:
        raise AnalysisUnavailableError(
            f"automation {automation_id} is no longer in Home Assistant "
            "(deleted or disabled there) — nothing to refine"
        )

    session = runtime.recording
    if session.holds_work(automation_id):
        raise AnalysisUnavailableError(
            "the recording card already holds work — create or discard it first"
        )
    # Structural baseline, re-checked under the command lock at staging.
    seen = session.changes

    allowed = set(runtime.observed_entities(hass))
    allowed |= set(record.demo_dict.get("entities") or ())
    allowed |= automation_entities(current)

    prompt = build_native_refine_prompt(current, message=message, allowed_entities=allowed)
    agent_id = entry.options.get(OPTION_AGENT_ID)
    async with llm_pass(
        hass,
        runtime,
        error_prefix="Refine failed",
        started=f"Refining native automation “{record.name}” ({automation_id})",
    ) as run:
        log_run(
            runtime,
            "info",
            f"Sending the change request ({len(prompt)} chars) to "
            f"{agent_id or 'the default conversation agent'} — a refine can "
            "take a minute or two",
        )
        call = agent_call or async_call_agent
        reply = await _ask_agent(call, hass, agent_id, prompt)

        def validate(config: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
            report = validate_native_automation(
                config,
                allowed_entities=allowed,
                service_exists=lambda domain, service: hass.services.has_service(domain, service),
            )
            for warning in report.warnings:
                log_run(runtime, "info", f"Refine: {warning}")
            if report.ok:
                return report.config, ""
            return None, "; ".join(report.errors[:3])

        config, _reply = await _negotiate_automation(
            runtime,
            reply,
            prompt=prompt,
            call=call,
            hass=hass,
            agent_id=agent_id,
            validate=validate,
            retry_hint=lambda kind: (
                _YAML_ONLY_RETRY
                if kind == "yaml"
                else "Write it again without what the refusal listed, using ONLY "
                "the entities and services it allows."
            ),
            terminal=lambda kind, detail, last: AnalysisUnavailableError(
                f"the agent reply was not automation YAML (starts: “{_reply_head(last)}”) — "
                + AGENT_TUNING_HINT
                if kind == "yaml"
                else "the revised automation was refused: " + detail
            ),
        )

        # Park on the session — the live automation is never touched here:
        # only Create automation (record_save) applies the revision. The row
        # already carries its name; only one still wearing the placeholder
        # may have a better one derived at Create (review #8 F5).
        staged = _staged_native_proposal(
            automation_id=automation_id,
            name=record.name,
            description=record.description,
            config=config,
            name_defaulted=record.name == RECORDED_ROUTINE_FALLBACK,
        )
        async with runtime.recording_command():
            if session.changes != seen:
                raise AnalysisUnavailableError(
                    "the recording changed while the model was thinking — nothing was "
                    "staged; try again"
                )
            session.proposal = staged
            session.proposal_id = automation_id
            session.touch()
            await runtime.async_persist_recording(hass)  # under the lock: F2
        run.finish(
            f"Refine staged for Create in {run.elapsed:.0f}s "
            "(the automation runs unchanged until Create)"
        )
        return staged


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
    behaviour = runtime.engine.behaviours.get(behaviour_id)
    if behaviour is None:
        raise AnalysisUnavailableError(f"no behaviour {behaviour_id} to refine")
    if not behaviour_id.startswith(BEHAVIOUR_ID_PREFIX):
        raise AnalysisUnavailableError(
            "only recorded automations can be refined this way — nightly "
            "candidates are refined through their analysis runs"
        )
    session = runtime.recording
    if session.holds_work(behaviour_id):
        raise AnalysisUnavailableError(
            "the recording card already holds work — create or discard it first"
        )
    # Structural baseline, re-checked under the command lock at staging.
    seen = session.changes
    async with llm_pass(
        hass,
        runtime,
        error_prefix="Refine failed",
        started=f"Refining recorded automation “{behaviour.name}” ({behaviour_id})",
    ) as run:
        prompt = build_behaviour_refine_prompt(behaviour, message)
        agent_id = entry.options.get(OPTION_AGENT_ID)
        log_run(
            runtime,
            "info",
            f"Sending the change request ({len(prompt)} chars) to "
            f"{agent_id or 'the default conversation agent'} — a refine can "
            "take a minute or two",
        )
        call = agent_call or async_call_agent
        reply = await _call_agent_with_json_repair(runtime, hass, agent_id, prompt, call)
        result = parse_automation_reply(reply, refine_session_from_behaviour(behaviour))
        if result is None:
            head = _reply_head(reply)
            raise AnalysisUnavailableError(
                f"the agent reply was not JSON (starts: “{head}”) — check the agent's "
                "model and max-tokens settings"
            )
        for what, why in result.dropped:
            log_run(runtime, "info", f"Refine: dropped {what}: {why}")
        for warning in result.warnings:
            log_run(runtime, "info", f"Refine: {warning}")
        if result.proposal is None:
            raise AnalysisUnavailableError(
                "the refined automation kept none of the existing steps — try rewording the request"
            )
        # Park on the session — the live automation is never touched here:
        # only Create automation (record_save) applies the revision.
        async with runtime.recording_command():
            if session.changes != seen:
                raise AnalysisUnavailableError(
                    "the recording changed while the model was thinking — nothing was "
                    "staged; try again"
                )
            session.proposal = result.proposal
            session.proposal_id = behaviour_id
            session.touch()
            await runtime.async_persist_recording(hass)  # under the lock: F2
        reply_line = str(result.proposal.get("reply") or "").strip()
        run.finish(
            f"Refine staged for Create in {run.elapsed:.0f}s "
            "(the automation runs unchanged until Create)"
            + (f" — “{reply_line}”" if reply_line else "")
        )
        return reply_line
