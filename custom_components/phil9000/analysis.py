"""Home Assistant plumbing for the optional LLM analyser and activity feed.

This module is the orchestration glue the panel and
services call — the authored-draft switch and the public surface. The
transport lives in ``agent``, recorder reads in ``history``, the log
subsystem in ``analysis_log`` and the passes in ``passes``; everything is
re-exported here so ``analysis.X`` remains the single external address.

Nothing here ever acts: proposals are inert until the user confirms them.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .agent import (
    _YAML_ONLY_RETRY,
    AgentCall,
    _ask_agent,
    _negotiate_automation,
    _pass_preamble,
    ai_enabled,
    llm_route_available,
)
from .analyser import parse_analysis_reply
from .analysis_log import llm_pass, log_run
from .automation_presentation import summarise_automation
from .automation_validate import (
    ha_service_exists,
    report_tolerates_placeholder,
    validate_native_automation,
)
from .const import PLACEHOLDER_SERVICE
from .errors import AnalysisUnavailableError, AuthoringError
from .history import ACTIVITY_LOOKBACK_HOURS, HistoryProvider, async_fetch_activity
from .learned import allowed_entities_for as learned_allowed_entities_for
from .models import Behaviour
from .passes import async_run_analysis, async_run_native_refine, async_run_recording_pass
from .pattern_native import compile_behaviour
from .proposal import containment_errors
from .yaml_store import dump_yaml_string

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)

# The single external address: panel handlers and services keep
# importing names through ``analysis`` even though they now live in the split
# modules. async_call_agent and its timeout are deliberately
# NOT re-exported — they are the tests' patch seam into ``agent``, and a dead
# alias here would let a stale patch silently no-op instead of failing.
__all__ = [
    "ACTIVITY_LOOKBACK_HOURS",
    "AnalysisUnavailableError",
    "AuthoringError",
    "AgentCall",
    "HistoryProvider",
    "ai_enabled",
    "async_author_learned",
    "async_fetch_activity",
    "async_run_analysis",
    "async_run_native_refine",
    "async_run_recording_pass",
    "llm_route_available",
    "llm_pass",
    "log_run",
    "parse_analysis_reply",
]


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

    agent_id, call = _pass_preamble(entry, use="propose with the model", agent_call=agent_call)

    def service_exists(domain: str, service: str) -> bool:
        return hass.services.has_service(domain, service)

    def clean(config: dict[str, Any]) -> dict[str, Any]:
        # PHIL9000 owns id/alias/description; never let the model set them.
        for key in ("id", "alias", "description"):
            config.pop(key, None)
        return config

    # v0.20.0: the contract is the compiled skeleton, not an opinion to
    # grade. A pattern that cannot compile natively — an earlier-step button
    # press, contradictory states, a legacy press with no device-trigger
    # config — cannot be authored around by the model either, so the
    # refusal fires BEFORE the ask. Triggers and learned actions are
    # evidence: containment below proves they survive the model's draft
    # verbatim. What the model IS free to rewrite is the temporal
    # conditions — that reasoning is the LLM route's whole purpose.
    try:
        skeleton = compile_behaviour(behaviour, press_triggers=runtime.press_triggers)
    except ValueError as err:
        raise AuthoringError(str(err)) from err
    contract: dict[str, Any] = {
        "triggers": list(skeleton.config.get("triggers") or []),
        # The no-actions placeholder is not a taught action: choosing a real
        # one there is the model's job, and the create gate re-validates.
        "actions": [
            action
            for action in skeleton.config.get("actions") or []
            if action.get("action") != PLACEHOLDER_SERVICE
        ],
    }

    def validate(config: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        report = validate_native_automation(
            clean(dict(config)), allowed_entities=allowed, service_exists=service_exists
        )
        for warning in report.warnings:
            log_run(runtime, "info", f"Author draft: {warning}")
        # A missing placeholder notification service is not a defect of the
        # pattern (build_behaviour_draft applies the same tolerance); the
        # create gate re-validates everything against the live whitelist.
        # Both accepted paths return the validator's NORMALISED config —
        # weekday strings, no id/alias, corrected mode — so the previewed
        # draft matches what Create would write.
        if not (report.ok or report_tolerates_placeholder(report)):
            return None, "; ".join(report.errors[:3])
        containment = containment_errors(report.config, contract)
        if containment:
            return None, "; ".join(containment[:3])
        return report.config, ""

    prompt = authoring.build_pattern_yaml_prompt(
        behaviour, allowed_entities=allowed, triggers=list(skeleton.config.get("triggers") or [])
    )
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
                service_exists=ha_service_exists(hass),
                press_triggers=runtime.press_triggers,
            )
        except learned.LearnedCreateError as err:
            raise AuthoringError(str(err)) from err

    if authoring.decide_authoring_mode(runtime.llm_available, mode) == authoring.AUTHORED_LLM:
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
        "yaml": dump_yaml_string(config),
    }
