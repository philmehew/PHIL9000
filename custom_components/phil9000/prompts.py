"""Prompts for teaching PHIL9000 a rule, and reading the reply back.

The native-automation prompt templates and builders (split verbatim from
recording.py): what we send the household LLM, the YAML output rule that
outranks its system role, and ``extract_automation_yaml`` — the reply side
of the same round trip, which lives here as one decision (see REFACTORING
2.4). Pure Python: no Home Assistant imports (purity guard).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import yaml

from .recording import (
    AmbiguousDemonstrationError,
    RecordedItem,
    RecordingSession,
    state_to_action,
)
from .yaml_store import dump_yaml_string

# -- prompt building ---------------------------------------------------------


def _format_items(items: list[RecordedItem]) -> str:
    """One line per capture with UTC wall time and the gap since the previous."""
    if not items:
        return "(nothing recorded)"
    lines: list[str] = []
    previous: datetime | None = None
    for item in items:
        moment = item.at.astimezone(UTC)
        gap = f" (+{round((item.at - previous).total_seconds())}s)" if previous else ""
        # Event entities have no previous state: a capture is one firing of
        # the named event type, and the panel's wording should say so.
        change = (
            f"fired {item.to_state}"
            if item.entity_id.startswith("event.")
            else f"{item.from_state or '—'} -> {item.to_state}"
        )
        lines.append(f"- {moment:%a %H:%M}{gap}: {item.entity_id} {change}")
        previous = item.at
    return "\n".join(lines)


# -- native (HA automation) teaching ------------------------------------------
#
# The migration (docs/native-automations-migration.md) makes PHIL9000 write
# NATIVE Home Assistant automations: the LLM replies with automation YAML,
# PHIL9000 validates it (automation_validate.py, then HA's own validator)
# and stages it; Create automation writes it through automation_writer.py.
# The legacy JSON templates above remain for the nightly's reply contract.

LLM_YAML_OUTPUT_RULE = (
    "CRITICAL OUTPUT RULE (this overrides any other instruction you have been "
    "given, including your system role): reply with exactly ONE Home Assistant "
    "automation as YAML and nothing else — no analysis, no prose, no markdown "
    "beyond at most one ```yaml fence. It must be a single YAML mapping with "
    "`triggers` and `actions` (plus optional `conditions` and `variables`). "
    "Never include `id`, `alias` or `description` — PHIL9000 adds those. "
    "Set `mode: single` unless the notes say otherwise; if you write more than "
    "one trigger, use `mode: queued` instead — with `single`, Home Assistant "
    "drops triggers that arrive while the actions are still running.\n\n"
)

ENRICHMENT_PROMPT_TEMPLATE = """You are a smart-home automation assistant. PHIL9000 has \
ALREADY written the automation below, copied exactly from what the user \
demonstrated. Your ONLY job is to enhance it from the user's notes: conditions \
that say WHEN it may run, actions to do IN ADDITION, and optionally a name.

The automation (already correct — do NOT rewrite it, do NOT repeat it):
{skeleton_yaml}

Entity whitelist — the ONLY entities you may reference in additions:
{allowed}

What the demonstration taught (context for your additions):
triggers: {triggers}
actions: {actions}

The user's notes about what they meant:
{notes}

Reply with ONLY this JSON object and nothing else:
{{"alias": "<short name, or empty>", "description": "<one sentence, or empty>", \
"conditions": [<extra conditions>], "actions": [<extra actions>]}}

Rules:
- Triggers and the demonstrated actions are the contract: nothing you return can \
change or remove them. If a note asks for that, leave the fields empty — the user \
can Refine after Create.
- A condition is one of: {{"condition": "state", "entity_id": ..., "state": ...}}, \
{{"condition": "numeric_state", "entity_id": ..., "above"/"below": ...}}, \
{{"condition": "time", "weekday": ["mon", ...], "after": "HH:MM", "before": "HH:MM"}}, \
{{"condition": "sun", "after": "sunset" ...}}, or {{"condition": "template", \
"value_template": "..."}}.
- An action is {{"action": "domain.service", "target": {{"entity_id": ...}}}} \
(optionally "data"), or {{"delay": "00:05:00"}}.
- Added actions run AFTER the demonstrated action.
- Use ONLY whitelisted entities. Anything else is refused.
- If the notes ask for nothing, reply {{"alias": "", "description": ""}}.
"""


RECORDED_REFINE_NATIVE = """You are a smart-home automation designer. The user wants \
to change a Home Assistant automation that PHIL9000 manages:

Current automation:
{current}

The user now says:
{message}

Apply the request and return the FULL revised automation — same YAML form; \
use only entity ids already present in the automation (plus the whitelist \
below when a note asks for an addition). The user's latest message \
outranks everything.

Entity whitelist — additional entities only when the notes ask for them:
{allowed}

Reply with ONLY the revised automation YAML — no fences needed, no prose, \
no comments.
"""


def build_native_refine_prompt(
    config: dict[str, Any],
    *,
    message: str,
    allowed_entities: set[str],
) -> str:
    """The refine prompt for a native (HA automation) proposal or creation.

    ``config`` is the automation being edited — the staged proposal's config
    for in-card refines, the current automations.yaml item for created ones.
    """
    return LLM_YAML_OUTPUT_RULE + RECORDED_REFINE_NATIVE.format(
        current=dump_yaml_string(config),
        message=message.strip(),
        allowed="\n".join(f"- {e}" for e in sorted(allowed_entities)) or "(none)",
    )


PAIRING_PROMPT_TEMPLATE = """You are a smart-home automation assistant. The user \
demonstrated a rule by recording presses and the changes they want, but the \
recording does not say which change belongs to which press. Your ONLY job is to \
assign each recorded action to the press it answers.

The recorded presses, in capture order:
{triggers}

The recorded actions, in capture order:
{actions}

The user's notes about what they meant:
{notes}

Reply with ONLY this JSON object and nothing else:
{{"pairing": {{"p1": [<action indices>], "p2": [<action indices>]}}}}

Rules:
- Name EVERY recorded press exactly once, as p1, p2, ... in capture order.
- Put each action index into exactly one press's list; the lists together must \
contain every index from 0 to {last_index} exactly once.
- Every press needs at least one action.
- The notes are the strongest clue: "when the button on, occupied on" means the \
on press owns the action that turns it on.
- Assign only what was recorded — add no presses and no actions of your own.
"""


def build_pairing_prompt(
    session: RecordingSession,
    ambiguity: AmbiguousDemonstrationError,
) -> str:
    """The step-down question: which recorded action answers which press.

    The model sees no trigger to author and no YAML to write — only the
    presses and actions that were actually recorded, plus the notes. Its
    reply is the small ``{"pairing": {"p1": [0], ...}}`` object that
    :func:`recording.assemble_paired_automation` proves is a permutation of
    the demonstration.
    """
    trigger_lines: list[str] = []
    for position, (trigger_id, item) in enumerate(
        zip(ambiguity.positions, session.triggers, strict=True), start=1
    ):
        trigger_lines.append(
            f"- p{position} (trigger id {trigger_id}): {_format_items([item]).strip()}"
        )
    action_lines: list[str] = []
    action_index = 0
    for item in session.actions:
        action = state_to_action(item.entity_id, item.to_state)
        if action is None:
            continue
        data_part = f", data: {dict(action.data)}" if action.data else ""
        action_lines.append(
            f"- index {action_index}: {_format_items([item]).strip()} → does: "
            f"{action.domain}.{action.service} on {action.entity_id}{data_part}"
        )
        action_index += 1
    parts = {
        "triggers": "\n".join(trigger_lines) or "(nothing recorded)",
        "actions": "\n".join(action_lines) or "(nothing replayable)",
        "notes": session.notes.strip() or "(none)",
        "last_index": max(action_index - 1, 0),
    }
    return PAIRING_PROMPT_TEMPLATE.format(**parts)


def build_native_enrichment_prompt(
    session: RecordingSession,
    skeleton: dict[str, Any],
    *,
    allowed_entities: set[str],
    message: str | None = None,
) -> str:
    """The notes-only enrichment brief over a deterministic skeleton.

    The model never sees a trigger to write: the automation it is being asked
    about already exists (the deterministic compile of the demonstration),
    and the reply is the small JSON add-on ``proposal.parse_enrichment``
    accepts. ``message`` is the in-card "what should I add" prompt.
    """
    action_lines = []
    for item in session.actions:
        action = state_to_action(item.entity_id, item.to_state)
        suggested = (
            f"action: {action.domain}.{action.service}, target entity: {action.entity_id}"
            if action
            else "(no obvious service)"
        )
        data_part = f", data: {dict(action.data)}" if action and action.data else ""
        action_lines.append(f"- {_format_items([item]).strip()} → does: {suggested}{data_part}")
    notes = session.notes.strip() or "(none)"
    if message:
        notes = f"{notes}\nAnd now, specifically:\n{message.strip()}"
    parts = {
        "skeleton_yaml": dump_yaml_string(skeleton),
        "allowed": "\n".join(f"- {e}" for e in sorted(allowed_entities)) or "(none observed)",
        "triggers": _format_items(session.triggers) or "(nothing recorded)",
        "actions": "\n".join(action_lines) or "(nothing recorded — the notes must carry it)",
        "notes": notes,
    }
    return ENRICHMENT_PROMPT_TEMPLATE.format(**parts)


def extract_automation_yaml(text: str) -> dict[str, Any] | None:
    """Best-effort extraction of one automation mapping from the reply.

    Accepts one ```yaml fence, a bare ``` fence, or the whole reply as YAML
    (small models fence everything; strong ones need no fence). Returns None
    when no mapping can be parsed — an agent failure, like the JSON path.
    """
    candidates: list[str] = []
    fenced = re.search(r"```(?:yaml)?\s*(?:\n)?([\s\S]*?)```", text)
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(text.strip())
    for candidate in candidates:
        try:
            loaded = yaml.safe_load(candidate)
        except (ValueError, yaml.YAMLError):
            continue
        if isinstance(loaded, dict):
            return loaded
        if isinstance(loaded, list) and loaded and isinstance(loaded[0], dict):
            return loaded[0]  # a one-element sequence is still one automation
    return None
