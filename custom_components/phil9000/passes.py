"""The LLM passes (from analysis.py).

The nightly analysis, the recording propose/refine pass and the native
refine pass. Each: build the brief, negotiate with the agent, validate,
stage under the recording command lock. The passes keep their differences
explicit — shared helpers own only what was verbatim.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .activity import ring_history
from .agent import (
    _YAML_ONLY_RETRY,
    AgentCall,
    _ask_agent,
    _call_agent_with_json_repair,
    _log_sending,
    _negotiate_automation,
    _pass_preamble,
    _repair_prompt,
    _reply_head,
)
from .analyser import (
    DEFAULT_LOOKBACK_DAYS,
    build_prompt,
    covered_by_automation,
    evidence_trigger_key,
    extract_reply_json,
    parse_analysis_reply,
    summarise_history,
)
from .analysis_log import llm_pass, log_run
from .automation_presentation import suggest_native_name, summarise_automation
from .automation_validate import (
    automation_entities,
    build_allowed_entities,
    ha_service_exists,
    validate_native_automation,
)
from .const import (
    AGENT_TUNING_HINT,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    OPTION_ANALYSIS_DAYS,
    OPTION_CUSTOM_PROMPT,
    OPTION_NOTIFY_ENTITY,
    PREVIEW_LINES,
    RECORDED_ROUTINE_FALLBACK,
    truncate_description,
    truncate_name,
)
from .errors import AnalysisUnavailableError
from .history import HistoryProvider, _expand_specs, async_collect_history
from .models import Behaviour, BehaviourStatus
from .prompts import (
    build_native_enrichment_prompt,
    build_native_refine_prompt,
    build_pairing_prompt,
)
from .proposal import (
    containment_errors,
    merge_enrichment,
    parse_enrichment,
    pattern_evidence_from_recording_demo,
)
from .recording import (
    AmbiguousDemonstrationError,
    RecordingSession,
    assemble_paired_automation,
    direct_native_automation,
    mint_id,
)
from .support import AGING_DISMISS_RUNS
from .support import audit as run_support_audit
from .support import created_feedback as run_created_feedback
from .yaml_store import dump_yaml_string

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)


async def async_notify(hass: HomeAssistant, entry: ConfigEntry, title: str, message: str) -> None:
    """Send via the configured notify entity, else a persistent notification.

    Never raises: notification failures must not hide detections or results.
    """
    notify_entity = entry.options.get(OPTION_NOTIFY_ENTITY)
    try:
        if notify_entity:
            await hass.services.async_call(
                "notify",
                "send_message",
                {"title": title, "message": message},
                target={"entity_id": notify_entity},
                blocking=True,
            )
        else:
            await hass.services.async_call(
                "persistent_notification",
                "create",
                {"title": title, "message": message},
                blocking=True,
            )
    except Exception:  # noqa: BLE001 — a missing notifier must not hide anything
        _LOGGER.exception("Failed to deliver PHIL9000 notification: %s", title)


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
    read like the placeholder.
    """
    return {
        "native": True,
        "automation_id": automation_id,
        "name": truncate_name(name),
        "name_defaulted": name_defaulted,
        "description": truncate_description(description),
        "config": config,
        "summary": summarise_automation(config),
        "yaml": dump_yaml_string(config),
    }


async def _stage_under_command_lock(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    session: RecordingSession,
    seen: int,
    staged: dict[str, Any],
    proposal_id: str,
) -> None:
    """Park one staged proposal on the recording session.

    One definition of the whole staging contract the proposal and refine
    passes share: under the recording command lock, re-check the
    structural baseline captured before the agent call (a capture while
    the model was thinking invalidates the stage), then set, touch and
    persist. The persist runs INSIDE the lock: the panel's
    own commands commit under the same lock, so nothing can mutate the
    session while this write serialises it.
    """
    async with runtime.recording_command():
        if session.changes != seen:
            raise AnalysisUnavailableError(
                "the recording changed while the model was thinking — nothing was staged; try again"
            )
        session.proposal = staged
        session.proposal_id = proposal_id
        session.touch()
        await runtime.async_persist_recording(hass)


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

    Candidates are refined in place (the store keeps their ids, counters and
    any user-set name); new patterns enter as candidates. Confirmed and
    dismissed behaviours are never touched (enforced by the parser). Returns
    a summary ``{"refined": [names], "new": [names]}``; raises
    AnalysisUnavailableError when the run cannot proceed. Each outcome is
    also recorded in the panel's analysis log (``trigger`` says who started
    it: "manual", "service" or "nightly").
    """
    agent_id, call = _pass_preamble(entry, use="run analysis", agent_call=agent_call)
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
            hass, entry, runtime, history_provider, agent_id, call, notify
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


async def _automation_covers(hass: HomeAssistant) -> list[tuple[str, frozenset[str]]]:
    """``(name, entities)`` for every automation Home Assistant holds.

    UI-built automations arrive as config entries (their data IS the
    automation config); YAML-file items come through the writer. A disabled
    automation covers nothing — it does not run.
    """
    from .automation_writer import async_list_items  # function-local: purity guard

    covers: list[tuple[str, frozenset[str]]] = []
    for entry in hass.config_entries.async_entries("automation"):
        if entry.disabled_by is not None:
            continue
        entities = frozenset(automation_entities(dict(entry.data)))
        if entities:
            name = str(entry.data.get("alias") or entry.title or entry.entry_id)
            covers.append((name, entities))
    for item in await async_list_items(hass):
        if item.get("enabled") is False:
            continue
        entities = frozenset(automation_entities(item))
        if entities:
            name = str(item.get("alias") or item.get("id") or "unnamed automation")
            covers.append((name, entities))
    return covers


def _created_learned(runtime: Phil9000Runtime) -> list[Behaviour]:
    """Pseudo-behaviours for learned automations that already exist in HA.

    A created learned automation runs in Home Assistant, but the nightly
    must still know its pattern: rebuilt as CONFIRMED rows they take part
    in the prompt's "known" list and every parser guardrail — never
    updated, never re-proposed.
    """
    rows: list[Behaviour] = []
    for record in runtime.native_automations:
        demo = record.demo_dict  # the safe-read property
        if demo.get("kind") != "pattern" or not isinstance(demo.get("pattern"), dict):
            continue
        try:
            behaviour = Behaviour.from_dict(demo["pattern"])
        except (KeyError, TypeError, ValueError):
            # A corrupt stored pattern must not count as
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
    agent_id: str | None,
    call: AgentCall,
    notify: bool,
) -> dict[str, list[str]]:
    specs = list(entry.data.get(CONF_ENTITIES, []))
    exclude = list(entry.data.get(CONF_EXCLUDE_ENTITIES, []))
    days = int(entry.options.get(OPTION_ANALYSIS_DAYS, DEFAULT_LOOKBACK_DAYS))
    provider = history_provider or (
        lambda: async_collect_history(hass, _expand_specs(hass, specs, exclude), days)
    )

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

    existing = list(runtime.behaviours.values()) + _created_learned(runtime)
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
    _log_sending(
        runtime,
        prompt,
        agent_id,
        what="summary",
        size=f"{len(prompt) // 1000}k",
        note="LLM analysis can take a few minutes; results appear here when it replies",
    )
    # Transport failures arrive already friendly from _ask_agent inside.
    reply = await _call_agent_with_json_repair(runtime, hass, agent_id, prompt, call)

    # A reply that isn't JSON at all is an agent problem (wrong model,
    # error speech, a reasoning model whose content was starved by a small
    # max-tokens) — reporting it as "no new convincing patterns" hides the
    # misconfiguration, so fail the run with the evidence instead.
    if not reply.strip():
        raise AnalysisUnavailableError(
            "conversation agent returned an empty reply — "
            + AGENT_TUNING_HINT
            + " (a reasoning model can spend its whole output budget on "
            "hidden thinking and leave no content)"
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
        b for b in runtime.behaviours.values() if b.status is BehaviourStatus.CANDIDATE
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

    # Hand-built parity: the model has never seen the automations this
    # household already built in Home Assistant. A new pattern whose steps
    # are entities one existing automation uses together restates finished
    # work — drop it, naming the automation so the reason stays auditable.
    covers = await _automation_covers(hass)
    survivors = []
    for behaviour in result.new:
        automation_name = covered_by_automation(
            frozenset(step.entity_id for step in behaviour.steps), covers
        )
        if automation_name is None:
            survivors.append(behaviour)
        else:
            result.dropped.append(
                (
                    behaviour.name,
                    f"'{automation_name}' is an existing automation that already "
                    "uses the same entities",
                )
            )
    result.new = survivors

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
            runtime.behaviours[behaviour.id] = behaviour
        # Dismissals and audited occurrences are already mutated in place on
        # the stored rows, so one save persists the whole updated store.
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
    """One teaching turn over the recorded demonstration → a staged proposal.

    v0.20.0 architecture ("the taught triggers and actions are copied, never
    authored"): a FRESH proposal is compiled deterministically from the
    session (:func:`recording.direct_native_automation` — the same build the
    no-LLM Create runs, device triggers included), and the LLM's only role is
    a structured enrichment add-on from the user's notes
    (:func:`proposal.parse_enrichment`). The enrichment can add conditions
    and actions, never touch a trigger; invalid enrichment gets one repair
    retry and then falls back to the plain skeleton with a warning — a
    garnish must never sink a valid demonstration.

    ``message`` (the in-card Refine) still edits the STAGED proposal as full
    YAML with the user's word outranking everything: post-Create refinement
    semantics are unchanged, and the staged draft is what Refine rewrites.
    NOTHING is written to Home Assistant until Create (record_save).
    """
    agent_id, call = _pass_preamble(entry, use="use Propose", agent_call=agent_call)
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

    # The demonstration's own entities are always in the whitelist: they were
    # observed to record them (and the panel can propose right after a state
    # machine restart, before HA republishes every state).
    allowed = build_allowed_entities(
        runtime.observed_entities(hass), session.taught_entities, config=anchor
    )
    if anchor is None:
        return await _propose_enriched_skeleton(
            hass, runtime, call, agent_id, session, allowed=allowed
        )

    # -- in-card Refine of the staged proposal: full-YAML authorship stays
    # here on purpose — the user's message outranks the recording (v0.19.2
    # semantics, unchanged: Refine is the escape hatch). The equivalence gate
    # is exempt, exactly as before.
    prompt = build_native_refine_prompt(anchor, message=str(message), allowed_entities=allowed)
    # Structural baseline: re-checked under the command lock before staging
    # (below), so a Create/clear/mode-flip on another connection during the
    # model turn cannot strand this result on a session that no longer holds
    # the demonstration it was built from.
    seen = session.changes
    async with llm_pass(
        hass,
        runtime,
        error_prefix="Recording proposal failed",
        started="Recording refine started (native)",
    ) as run:
        _log_sending(
            runtime,
            prompt,
            agent_id,
            what="demonstration",
            note="a proposal can take a minute or two",
        )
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
                service_exists=ha_service_exists(hass),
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
                else "Write it again with ONLY the demonstrated entities: trigger on "
                "exactly the recorded entities and include EVERY suggested service "
                "call — nothing added, nothing dropped."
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
        # .
        name_defaulted = not alias and not name
        name = alias or name or suggest_native_name(config) or RECORDED_ROUTINE_FALLBACK
        description = str(raw.get("description", "")).strip() or description
        proposal_id = automation_id if automation_id else mint_id()
        summary = summarise_automation(config)
        staged = _staged_native_proposal(
            automation_id=proposal_id,
            name=name,
            description=description,
            config=config,
            name_defaulted=name_defaulted,
        )
        await _stage_under_command_lock(hass, runtime, session, seen, staged, proposal_id)
        for line in summary[:PREVIEW_LINES]:
            log_run(runtime, "info", f"Staged: {line}")
        run.finish(
            f"Recording refine finished in {run.elapsed:.0f}s — staged "
            f"“{name}” for Create (nothing written to Home Assistant yet)"
        )
        return staged


async def _pair_ambiguous_demonstration(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    call: AgentCall,
    agent_id: str | None,
    ambiguity: AmbiguousDemonstrationError,
    *,
    session: RecordingSession,
    allowed: set[str],
) -> dict[str, Any]:
    """One narrow model turn: group recorded actions under recorded presses.

    No YAML and no triggers: the reply is ``{"pairing": {"p1": [0], ...}}``
    and :func:`assemble_paired_automation` proves it is a permutation of the
    demonstration before the ``choose`` is built. An unusable pairing gets
    one repair retry; after that the original refusal stands (the re-record
    remedy), so the step-down can never be worse than refusing.
    """
    prompt = build_pairing_prompt(session, ambiguity)
    _log_sending(
        runtime,
        prompt,
        agent_id,
        what="demonstration",
        note="the model is pairing each recorded action with the press it answers",
    )
    reply = await _call_agent_with_json_repair(runtime, hass, agent_id, prompt, call)
    detail = ""
    for attempt in (0, 1):
        payload = extract_reply_json(reply)
        pairing = payload.get("pairing") if isinstance(payload, dict) else None
        errors: list[str] = []
        config: dict[str, Any] | None = None
        if not isinstance(payload, dict):
            errors.append("the reply was not JSON")
        elif "pairing" not in payload:
            errors.append('the reply carried no "pairing" object')
        else:
            try:
                config = assemble_paired_automation(ambiguity, pairing)
            except ValueError as err:
                errors.append(str(err))
        if config is not None:
            report = validate_native_automation(
                config,
                allowed_entities=allowed,
                service_exists=ha_service_exists(hass),
            )
            for warning in report.warnings:
                log_run(runtime, "info", f"Recording proposal: {warning}")
            errors.extend(report.errors[:3])
            if not errors:
                errors.extend(await _ha_item_refusal(hass, config))
            if not errors:
                log_run(
                    runtime,
                    "info",
                    "PHIL9000 recording proposal: the demonstration was ambiguous — the "
                    "model paired each recorded action with the press it answers",
                )
                return config
        detail = "; ".join(errors[:3])
        if attempt == 1:
            break
        log_run(
            runtime,
            "info",
            f"The recorded-action pairing was refused: {detail} — asking again (one retry)",
        )
        reply = await _ask_agent(
            call,
            hass,
            agent_id,
            _repair_prompt(
                prompt=prompt,
                failure=f"your pairing was refused: {detail}",
                retry=(
                    'Return ONLY {"pairing": {...}} assigning every recorded action '
                    "index exactly once to the press it answers."
                ),
                previous=reply,
            ),
        )
    raise AnalysisUnavailableError(f"{ambiguity} (the model's pairing was refused: {detail})")


async def _propose_enriched_skeleton(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    call: AgentCall,
    agent_id: str | None,
    session: RecordingSession,
    *,
    allowed: set[str],
) -> dict[str, Any]:
    """Deterministic skeleton first; the LLM only enriches it from the notes.

    The skeleton is the demonstration copied — device-trigger configs and
    all (v0.20.0: compiled, never authored). When the compile refuses because
    the demonstration recorded both halves of a toggle pair without saying
    which press answers which, the pass steps down ONCE: the model is asked
    to group the recorded actions under the recorded presses
    (:func:`build_pairing_prompt`), the answer is proven against the compile
    (:func:`assemble_paired_automation`) and PHIL9000 still writes the
    ``choose``. Determinism stays the primary author; ambiguity is the only
    refusal that steps down.

    The model's JSON add-on is folded in, proven against the skeleton by
    ``containment_errors`` and put through both validators; a refused
    enrichment gets one repair retry, then the plain skeleton stages with a
    warning — enhancement is a garnish and must not sink a valid
    demonstration.
    """
    seen = session.changes
    pairing_note = ""
    async with llm_pass(
        hass,
        runtime,
        error_prefix="Recording proposal failed",
        started="Recording proposal started (compiled build + notes enrichment)",
    ) as run:
        try:
            skeleton = direct_native_automation(
                session, press_triggers=runtime.press_triggers, require_actions=False
            )
        except AmbiguousDemonstrationError as ambiguity:
            skeleton = await _pair_ambiguous_demonstration(
                hass,
                runtime,
                call,
                agent_id,
                ambiguity,
                session=session,
                allowed=allowed,
            )
            pairing_note = (
                "this demonstration was ambiguous — the model paired each recorded "
                "action with the press it answers; check the branches before Create"
            )
        except ValueError as err:
            raise AnalysisUnavailableError(str(err)) from err
        prompt = build_native_enrichment_prompt(session, skeleton, allowed_entities=allowed)
        _log_sending(
            runtime,
            prompt,
            agent_id,
            what="demonstration",
            note="the build is instant; the notes pass can take a minute",
        )
        reply = await _call_agent_with_json_repair(runtime, hass, agent_id, prompt, call)

        config = skeleton
        enrichment: dict[str, Any] = {}
        note = ""
        for attempt in (0, 1):
            parsed, errors = parse_enrichment(extract_reply_json(reply))
            merged: dict[str, Any] | None = None
            if not errors:
                merged = merge_enrichment(skeleton, parsed)
                if not merged.get("actions"):
                    errors.append(
                        "the automation would have no actions — record a change or "
                        "describe one clearly in the notes"
                    )
                else:
                    errors.extend(containment_errors(merged, skeleton))
                    if not errors:
                        report = validate_native_automation(
                            merged,
                            allowed_entities=allowed,
                            service_exists=ha_service_exists(hass),
                        )
                        for warning in report.warnings:
                            log_run(runtime, "info", f"Recording proposal: {warning}")
                        errors.extend(report.errors[:3])
                        if not errors:
                            errors.extend(await _ha_item_refusal(hass, merged))
            if not errors:
                config, enrichment = merged or skeleton, parsed
                break
            detail = "; ".join(errors[:3])
            if attempt == 0:
                log_run(
                    runtime,
                    "info",
                    f"The enrichment was refused: {detail} — asking again (one retry)",
                )
                reply = await _ask_agent(
                    call,
                    hass,
                    agent_id,
                    _repair_prompt(
                        prompt=prompt,
                        failure=f"your enrichment was refused: {detail}",
                        retry=(
                            "Return the JSON object again using only whitelisted entities "
                            "and valid Home Assistant condition/action entries — or leave "
                            "conditions and actions empty."
                        ),
                        previous=reply,
                    ),
                )
                continue
            if not skeleton.get("actions"):
                # The no-sink rule protects a valid DEMONSTRATION. A
                # notes-only demo whose every enhancement was refused has no
                # valid build to fall back to — staging it would park a
                # proposal Create can only refuse (HA wants an action).
                raise AnalysisUnavailableError(
                    f"nothing replayable was recorded and the notes produced no usable "
                    f"action ({detail[:200]}) — record a change, or describe one the "
                    "household can actually perform"
                )
            log_run(
                runtime,
                "warning",
                f"The enrichment was refused twice ({detail}) — staging the automation "
                "exactly as demonstrated",
            )
            note = (
                f"the model's enhancement was refused ({detail[:200]}) — this proposal is "
                "exactly what was demonstrated"
            )

        alias = str(enrichment.get("alias") or "").strip()
        name_defaulted = not alias
        name = alias or suggest_native_name(config) or RECORDED_ROUTINE_FALLBACK
        description = str(enrichment.get("description") or "").strip()
        proposal_id = mint_id()
        summary = summarise_automation(config)
        staged = _staged_native_proposal(
            automation_id=proposal_id,
            name=name,
            description=description,
            config=config,
            name_defaulted=name_defaulted,
        )
        if note:
            staged["note"] = note
        elif pairing_note:
            staged["note"] = pairing_note
        await _stage_under_command_lock(hass, runtime, session, seen, staged, proposal_id)
        for line in summary[:PREVIEW_LINES]:
            log_run(runtime, "info", f"Staged: {line}")
        run.finish(
            f"Recording proposal finished in {run.elapsed:.0f}s — staged “{name}” for "
            "Create (nothing written to Home Assistant yet)"
        )
        return staged


async def _ha_item_refusal(hass: HomeAssistant, config: dict[str, Any]) -> list[str]:
    """HA's own validator as a staging-time preview of Create.

    The writer runs it on the real item; running it here means a proposal the
    panel shows is one HA has already accepted (schema, device triggers and
    templates included) — Create cannot be surprised by the model's additions.
    """
    from .automation_writer import async_validate_item

    try:
        await async_validate_item(hass, {"id": "phil9000_proposal_check", **config})
    except Exception as err:  # noqa: BLE001 — HA's refusal text is the detail
        return [str(err)]
    return []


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
    agent_id, call = _pass_preamble(entry, use="use Refine", agent_call=agent_call)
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

    allowed = build_allowed_entities(
        runtime.observed_entities(hass),
        record.demo_dict.get("entities") or (),
        config=current,
    )

    prompt = build_native_refine_prompt(current, message=message, allowed_entities=allowed)
    async with llm_pass(
        hass,
        runtime,
        error_prefix="Refine failed",
        started=f"Refining native automation “{record.name}” ({automation_id})",
    ) as run:
        _log_sending(
            runtime,
            prompt,
            agent_id,
            what="change request",
            note="a refine can take a minute or two",
        )
        reply = await _ask_agent(call, hass, agent_id, prompt)

        def validate(config: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
            report = validate_native_automation(
                config,
                allowed_entities=allowed,
                service_exists=ha_service_exists(hass),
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
        # may have a better one derived at Create.
        staged = _staged_native_proposal(
            automation_id=automation_id,
            name=record.name,
            description=record.description,
            config=config,
            name_defaulted=record.name == RECORDED_ROUTINE_FALLBACK,
        )
        await _stage_under_command_lock(hass, runtime, session, seen, staged, automation_id)
        run.finish(
            f"Refine staged for Create in {run.elapsed:.0f}s "
            "(the automation runs unchanged until Create)"
        )
        return staged
