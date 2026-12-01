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

from .recording import RecordedItem, RecordingSession, state_to_action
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

NATIVE_PROMPT_TEMPLATE = """You are a smart-home automation designer. The user taught \
PHIL9000 a rule by demonstration: they recorded the household events that \
should set the automation off (the TRIGGERS), then performed the changes the \
automation must reproduce (the ACTIONS). Write the Home Assistant automation that does this.

Entity whitelist — use ONLY these exact entity ids in triggers, conditions, templates \
and actions:
{allowed}

Recorded TRIGGERS, in the order they happened (times UTC; "+Ns" is the gap since the \
previous trigger). "event.*" entities are buttons/remotes: "fired <type>" is one press:
{triggers}

Recorded ACTIONS — state changes the user caused. Each line ends with the exact \
Home Assistant service call that reproduces it — use those verbatim:
{actions}

User notes about what they meant:
{notes}

How to shape it:
- A recorded trigger becomes a state trigger: `platform: state`, `entity_id: <the exact \
entity>`, and `to: <recorded to_state>` when a target state was recorded. Buttons and \
remotes (event.*, input_button) fire whenever they fire: use `platform: state` with NO \
`to:` key — an event entity's state is the last press's timestamp, never a value you \
can match. NEVER write `platform: event`: the bus event behind an event entity is not \
named after the entity, and an invented `event_type` can never fire.
- A recorded action becomes its suggested service call, targeting the recorded entity. \
Only use an entity outside the whitelist when a note explicitly asks for one — it will \
be refused otherwise.
- A PAIRED demonstration — distinct triggers of the same entity, each with its own \
action — is ONE automation with `choose`, branching on `trigger.to_state.state` (note \
the `.state`: `trigger.to_state` on its own is an object and comparing it to a string \
is ALWAYS false). For a BUTTON (event.*) pair the state is a press timestamp: write \
ONE state trigger on the button (duplicate triggers fire more than once per press) and \
branch on `trigger.to_state.attributes.event_type == '<recorded fired type>'` instead. \
Example \
(pause the TV → light on, resume the TV → light off):
  triggers:
    - platform: state
      entity_id: media_player.tv
      to: paused
    - platform: state
      entity_id: media_player.tv
      to: playing
  actions:
    - choose:
        - conditions: "{{ '{{' }} trigger.to_state.state == 'paused' {{ '}}' }}"
          sequence:
            - action: light.turn_on
              target:
                entity_id: light.big
        - conditions: "{{ '{{' }} trigger.to_state.state == 'playing' {{ '}}' }}"
          sequence:
            - action: light.turn_off
              target:
                entity_id: light.big
- When the notes imply a schedule (weekdays, evenings...) add a `time` condition with \
`weekday` / `after` / `before` instead of building it into the triggers.
- The demonstration is the contract: the automation triggers on EXACTLY the recorded \
entities and performs EVERY recorded action's suggested service call — no recorded \
action dropped, no trigger or action added that was not demonstrated. If something is \
missing, the user records it (Refine changes things only after Create).
- `mode: single` unless the notes say otherwise.

Reply with ONLY the automation YAML — no fences needed, no prose, no code comments.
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


def build_native_recording_prompt(
    session: RecordingSession,
    *,
    allowed_entities: set[str],
) -> str:
    """The teach-by-demonstration prompt for a NATIVE automation.

    Same demonstration evidence as the legacy flow; the reply is automation
    YAML for the whitelist validator. Each recorded action line ends with the
    deterministic service call `state_to_action` derives, so the model uses
    verified calls rather than guessing.
    """
    action_lines = []
    for item in session.actions:
        action = state_to_action(item.entity_id, item.to_state)
        suggested = (
            f"action: {action.domain}.{action.service}, target entity: {action.entity_id}"
            if action
            else "(no obvious service — pick one that produces this state)"
        )
        data_part = f", data: {dict(action.data)}" if action and action.data else ""
        action_lines.append(
            f"- {_format_items([item]).strip()} → suggested: {suggested}{data_part}"
        )
    parts = {
        "allowed": "\n".join(f"- {e}" for e in sorted(allowed_entities)) or "(none observed)",
        "triggers": _format_items(session.triggers) or "(nothing recorded)",
        "actions": "\n".join(action_lines) or "(nothing recorded)",
        "notes": session.notes.strip() or "(none)",
    }
    return LLM_YAML_OUTPUT_RULE + NATIVE_PROMPT_TEMPLATE.format(**parts)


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
