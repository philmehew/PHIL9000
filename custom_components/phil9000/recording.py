"""Recorded teaching sessions: user-demonstrated triggers and actions.

Pure Python — no Home Assistant imports (guarded by tests/test_purity.py).

The Record flow: the user arms **trigger** capture and performs (or waits for)
the events that mark a situation, then arms **action** capture and performs the
change the automation should later replay. Recorded items are reviewed and
pruned in the panel; the LLM turns the demonstration (plus the user's notes)
into a full automation proposal, which the user refines by chat and finally
creates as a CONFIRMED behaviour — the rule was taught explicitly, so it skips
the candidate phase (unlike LLM-discovered patterns from analyser.py).

This module owns the session model, the proposal prompts and their guardrails;
capturing events and calling the agent are Home Assistant concerns (see
__init__.py and analysis.py).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from typing import Any

import yaml

from .analyser import LLM_JSON_OUTPUT_RULE, extract_reply_json
from .models import Behaviour, BehaviourAction, BehaviourStatus, BehaviourStep
from .subscriptions import is_valid_entity_id

MODES = frozenset({"trigger", "action"})
# Per-mode capture caps: a chatty sensor in trigger mode must not flood the
# session (or the recording file); the oldest captures drop first.
MAX_ITEMS_PER_MODE = 100
# Refinement chat kept on the session (oldest trimmed) — enough context for
# "actually, make that weekdays only" without re-sending a running dialogue.
MAX_CONVERSATION_TURNS = 12
BEHAVIOUR_ID_PREFIX = "rec-"

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# to_state wildcard: match any new state (entities whose state never repeats).
ANY_CHANGE = "*"

# Domains that only *sense* the world (or are press streams). A change here
# is never a demonstration of an action: nobody replays "temperature was
# 22.5" or "the door sensor read on", so action-mode capture skips them even
# for unobserved entities — otherwise a recording session fills with sensor
# chatter while the user is busy demonstrating real devices. Triggers are
# unaffected: sensing domains are exactly what trigger capture is for.
SENSING_DOMAINS = frozenset(
    {
        "assist_satellite",
        "binary_sensor",
        "camera",
        "date",
        "datetime",
        "device_tracker",
        "event",
        "image",
        "location",
        "person",
        "sensor",
        "stt",
        "sun",
        "time",
        "tts",
        "update",
        "wake_word",
        "weather",
    }
)


def is_actionable_capture(entity_id: str) -> bool:
    """Whether a state change to entity_id may be captured as a demonstrated action."""
    return entity_id.partition(".")[0] not in SENSING_DOMAINS


def _looks_like_timestamp(state: str) -> bool:
    """True for datetime-shaped states (input_button helpers report press time)."""
    if not state or not state[0].isdigit():
        return False
    try:
        datetime.fromisoformat(state)
    except ValueError:
        return False
    return True


@dataclass(slots=True)
class RecordedItem:
    """One captured state change, tagged to the trigger or action bucket."""

    entity_id: str
    from_state: str | None
    to_state: str
    at: datetime
    item_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "entity_id": self.entity_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "at": self.at.astimezone(UTC).isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordedItem:
        return cls(
            entity_id=str(data["entity_id"]),
            from_state=data.get("from_state"),
            to_state=str(data["to_state"]),
            at=datetime.fromisoformat(str(data["at"])),
            item_id=str(data.get("item_id") or uuid.uuid4().hex[:8]),
        )


@dataclass(slots=True)
class RecordingSession:
    """The single household recording session (mode + captures + notes + proposal)."""

    mode: str | None = None  # None | "trigger" | "action"
    triggers: list[RecordedItem] = field(default_factory=list)
    actions: list[RecordedItem] = field(default_factory=list)
    notes: str = ""
    proposal: dict[str, Any] | None = None
    # Id of the pending candidate behaviour the proposal was materialized as
    # in the engine: refines rewrite it in place, confirming it (in the list
    # or via Create) keeps the id stable, discarding removes it.
    proposal_id: str | None = None
    conversation: list[dict[str, str]] = field(default_factory=list)
    started_at: datetime | None = None

    # -- capture ----------------------------------------------------------

    def set_mode(self, mode: str | None) -> None:
        """Arm a capture mode ("trigger"/"action") or disarm with None/"off"."""
        if mode == "off":
            mode = None
        if mode is not None and mode not in MODES:
            raise ValueError(f"unknown recording mode {mode!r}")
        self.mode = mode
        if mode is not None and self.started_at is None:
            self.started_at = datetime.now(UTC)

    def capture(
        self,
        kind: str,
        entity_id: str,
        from_state: str | None,
        to_state: str,
        at: datetime,
    ) -> RecordedItem:
        """Append a captured row to its bucket (capped, oldest dropped)."""
        item = RecordedItem(entity_id=entity_id, from_state=from_state, to_state=to_state, at=at)
        bucket = self.triggers if kind == "trigger" else self.actions
        bucket.append(item)
        if len(bucket) > MAX_ITEMS_PER_MODE:
            del bucket[:-MAX_ITEMS_PER_MODE]
        return item

    def remove(self, kind: str, item_id: str) -> bool:
        """Delete one captured item; False when the id is unknown."""
        bucket = self.triggers if kind == "trigger" else self.actions
        for index, item in enumerate(bucket):
            if item.item_id == item_id:
                del bucket[index]
                return True
        return False

    def clear_kind(self, kind: str) -> int:
        """Empty one capture bucket (the panel's clear-all); rows removed."""
        bucket = self.triggers if kind == "trigger" else self.actions
        count = len(bucket)
        bucket.clear()
        return count

    def add_turn(self, role: str, text: str) -> None:
        self.conversation.append({"role": role, "text": text})
        if len(self.conversation) > MAX_CONVERSATION_TURNS:
            del self.conversation[:-MAX_CONVERSATION_TURNS]

    def clear(self) -> None:
        """Discard everything (called after the behaviour is created)."""
        self.mode = None
        self.triggers = []
        self.actions = []
        self.notes = ""
        self.proposal = None
        self.proposal_id = None
        self.conversation = []
        self.started_at = None

    def is_empty(self) -> bool:
        """True when there is nothing to show or act on."""
        return not (
            self.mode
            or self.triggers
            or self.actions
            or self.notes.strip()
            or self.proposal
            or self.started_at
        )

    # -- serialisation ------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "triggers": [i.to_dict() for i in self.triggers],
            "actions": [i.to_dict() for i in self.actions],
            "notes": self.notes,
            "proposal": self.proposal,
            "proposal_id": self.proposal_id,
            "conversation": list(self.conversation),
            "started_at": self.started_at.isoformat() if self.started_at else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordingSession:
        """Lenient load: unknown fields ignored, broken items skipped."""
        session = cls()
        mode = data.get("mode")
        if mode in MODES:
            session.mode = str(mode)
        started = data.get("started_at")
        if isinstance(started, str):
            try:
                session.started_at = datetime.fromisoformat(started)
            except ValueError:
                session.started_at = None
        session.notes = str(data.get("notes") or "")
        if isinstance(data.get("proposal"), dict):
            session.proposal = data["proposal"]
        if isinstance(data.get("proposal_id"), str) and data["proposal_id"]:
            session.proposal_id = data["proposal_id"]
        conversation = data.get("conversation")
        if isinstance(conversation, list):
            session.conversation = [
                turn
                for turn in conversation
                if isinstance(turn, dict) and turn.get("role") in ("user", "assistant")
            ][-MAX_CONVERSATION_TURNS:]
        for key, bucket in (("triggers", session.triggers), ("actions", session.actions)):
            raw = data.get(key)
            if not isinstance(raw, list):
                continue
            for item in raw[:MAX_ITEMS_PER_MODE]:
                if not isinstance(item, dict) or not item.get("entity_id") or not item.get("at"):
                    continue
                try:
                    bucket.append(RecordedItem.from_dict(item))
                except (TypeError, ValueError):
                    continue  # skip unreadable rows rather than lose the session
        return session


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


def _format_known(known: list[Behaviour]) -> str:
    if not known:
        return "(none)"
    return "\n".join(f"- {b.name} [{b.status.value}]" for b in known)


RECORD_REPLY_SCHEMA: dict[str, Any] = {
    # Documents the reply contract the prompt asks for and the parser
    # enforces — same treatment as analyser.ANALYSIS_REPLY_SCHEMA: handed to
    # ai_task structured output only once Home Assistant's serializer bug is
    # fixed (see analysis._async_call_ai_task_agent).
    "type": "object",
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "description": {"type": "string"},
        "steps": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string", "minLength": 3},
                    "to_state": {"type": "string", "minLength": 1},
                    "max_gap_seconds": {"type": "integer", "minimum": 5, "maximum": 86400},
                },
                "required": ["entity_id", "to_state"],
            },
        },
        "weekdays": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 7}},
        "time_start": {"type": "string", "description": "HH:MM UTC"},
        "time_end": {"type": "string", "description": "HH:MM UTC"},
        "cooldown_seconds": {"type": "integer", "minimum": 30, "maximum": 86400},
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string", "minLength": 1},
                    "service": {"type": "string", "minLength": 1},
                    "entity_id": {"type": "string"},
                    "data": {"type": "object"},
                },
                "required": ["domain", "service"],
            },
        },
        "reply": {"type": "string", "description": "one or two sentences to the user"},
    },
    "required": ["name", "steps", "actions"],
}

RECORD_PROMPT_TEMPLATE = """You are a smart-home automation designer. The user taught PHIL9000 \
a rule by demonstration: they recorded the household events that mark the situation (the \
TRIGGERS), then performed the changes the automation should later replay (the ACTIONS). \
Turn this one demonstration into the automation the user most likely means.

Recorded TRIGGERS, in the order they happened (times UTC; "+Ns" is the gap since the \
previous trigger). "event.*" entities are buttons/remotes: "fired <type>" is one \
press — keep the type as the exact to_state (presses repeat, unlike timestamps):
{triggers}

Recorded ACTIONS — state changes the user caused, which the automation must reproduce:
{actions}

User notes about what they meant:
{notes}

Behaviours this household already knows (name [status]) — do not duplicate one:
{known}

Decide the sensible generalisation:
- "steps" are the triggers: use ONLY the recorded trigger entities with their recorded \
target states, in the order that best detects the situation. Where a recorded new state \
is a press timestamp or otherwise never repeats (an input_button helper), use \
"to_state": "*" — any change.
- "max_gap_seconds": the observed gap with room to breathe (usually 2-4x, minimum 60).
- "weekdays" (ISO 1=Mon..7=Sun) and "time_start"/"time_end" ("HH:MM" UTC): set them only \
when the demo or notes clearly imply a schedule (an evening demo with lights-on suggests \
a night window); leave weekdays empty and times unset when the rule should work any time. \
The user's notes outrank your guesses.
- "actions": one entry per recorded action, expressed as the Home Assistant service call \
that produces that state (a light going off to on is light.turn_on), enriched with "data" \
when the notes ask for it (brightness, volume, message...). Add an entity that was not \
recorded only when a note explicitly asks for it.
- "cooldown_seconds": how close two runs may be (default 3600).

Reply with ONLY a JSON object (no prose, no code fences):
{{"name": "short human name", "description": "one sentence of what the automation does", \
"steps": [{{"entity_id": "...", "to_state": "...", "max_gap_seconds": 600}}], \
"weekdays": [], "time_start": "HH:MM", "time_end": "HH:MM", "cooldown_seconds": 3600, \
"actions": [{{"domain": "light", "service": "turn_on", "entity_id": "light.example", \
"data": {{}}}}], "reply": "one or two sentences to the user: what you built, and anything \
the notes asked for that you could not express"}}
"""

RECORD_REFINE_TEMPLATE = """You are a smart-home automation designer. The user recorded a \
demonstration (TRIGGERS + ACTIONS) and you previously proposed this automation:
{proposal}

The demonstration again, for reference (times UTC):
{triggers}

Actions the user performed:
{actions}

User notes:
{notes}

Conversation so far:
{conversation}

The user now says:
{message}

Apply the request and return the FULL revised automation — same shape as before, steps \
may still only use the recorded trigger entities. The user's latest message outranks \
everything. Reply with ONLY a JSON object (no prose, no code fences), including a "reply" \
field: one or two sentences telling the user what you changed.
"""

RECORDED_REFINE_TEMPLATE = """You are a smart-home automation designer. The user wants to change \
an automation they created in PHIL9000 by demonstration:

Existing automation:
{proposal}

The user now says:
{message}

Apply the request and return the FULL revised automation — same shape as above; steps may \
only use the entity ids already in "steps". The user's latest message outranks everything. \
Reply with ONLY a JSON object (no prose, no code fences), including a "reply" field: one or \
two sentences telling the user what you changed.
"""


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
`to:` key.
- A recorded action becomes its suggested service call, targeting the recorded entity. \
Only use an entity outside the whitelist when a note explicitly asks for one — it will \
be refused otherwise.
- A PAIRED demonstration — distinct triggers of the same entity, each with its own \
action — is ONE automation with `choose`, branching on `trigger.to_state.state` (note \
the `.state`: `trigger.to_state` on its own is an object and comparing it to a string \
is ALWAYS false). Example \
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
        current=yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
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


def _summarise_trigger(trigger: dict[str, Any]) -> str:
    platform = str(trigger.get("platform", trigger.get("trigger", "")))
    entity = trigger.get("entity_id")
    entity = ", ".join(str(e) for e in entity) if isinstance(entity, list) else str(entity or "")
    to_state = trigger.get("to", trigger.get("to_state", trigger.get("state")))
    if platform == "time":
        days = (
            f" ({','.join(str(w) for w in trigger['weekday'])})" if trigger.get("weekday") else ""
        )
        return f"every day at {trigger.get('at', '?')}{days}"
    if platform == "sun":
        offset = f" at {trigger['offset']}" if trigger.get("offset") else ""
        return f"sun {trigger.get('event', '?')}{offset}"
    if platform == "numeric_state":
        edge = "above" if trigger.get("above") else ("below" if trigger.get("below") else "")
        value = trigger.get("above", trigger.get("below", "?"))
        return f"when {entity} {edge} {value}".strip()
    if platform == "homeassistant":
        return f"Home Assistant {trigger.get('event', '?')}"
    if platform == "template":
        return "custom template trigger"
    if platform == "state":
        base = f"when {entity} changes"
        if to_state:
            base += f" to {to_state}"
        for_state = trigger.get("for")
        if for_state:
            base += f" (staying {json.dumps(for_state)})"
        return base
    if platform == "event":
        fired = trigger.get("event_data", {}).get("type", to_state)
        return f"when {entity} fires {fired}" if fired else f"when {entity} fires"
    return f"custom trigger ({platform})"


_BRANCH_LITERAL = re.compile(r"(?:trigger\.to_state\.state|trigger\.id)\s*==\s*['\"]([^'\"]+)['\"]")


def _branch_label(condition: Any, id_map: dict[str, str] | None) -> str:
    """Short human label for one choose branch condition.

    The two shapes PHIL9000 actually sees: ``trigger.to_state.state == 'x'``
    (the model's toggle idiom) and ``trigger.id == 'tN'`` (direct builds).
    Anything else stays honest as “a condition”.
    """
    if isinstance(condition, str):
        template = condition  # HA's shorthand: conditions: "{{ ... }}"
    elif not isinstance(condition, dict):
        return "a condition"
    elif condition.get("condition") == "state":
        return f"{condition.get('entity_id', 'condition')} is {condition.get('state', '?')}"
    else:
        template = str(condition.get("value_template", ""))
    match = _BRANCH_LITERAL.search(template)
    if match:
        value = match.group(1)
        if "trigger.id" in template and id_map:
            return id_map.get(value, value)
        return value
    return "a condition"


def _summarise_script_action(
    action: dict[str, Any], id_map: dict[str, str] | None = None
) -> list[str]:
    verb = action.get("action") or action.get("service")
    if isinstance(verb, str) and verb:
        target = action.get("target") or {}
        entities = target.get("entity_id") if isinstance(target, dict) else None
        entities = entities or action.get("entity_id")
        if isinstance(entities, list):
            entities = ", ".join(str(e) for e in entities)
        data_part = ", ".join(f"{k}={v}" for k, v in (action.get("data") or {}).items())
        line = f"{verb} {entities}" if entities else str(verb)
        return [f"{line} ({data_part})" if data_part else line]
    if "delay" in action:
        return [f"wait {action['delay']}"]
    if "wait_template" in action:
        return ["wait for a condition"]
    if "choose" in action:
        lines: list[str] = []
        for branch in action.get("choose") or []:
            branch_conds = branch.get("conditions")
            if isinstance(branch_conds, str):
                branch_conds = [branch_conds]  # ONE shorthand condition, not chars
            when = "; ".join(
                _branch_label(c, id_map) for c in branch_conds or [] if isinstance(c, dict | str)
            )
            when = when or "always"
            for sub in branch.get("sequence", []) or []:
                lines.extend(
                    f"when {when} → {line}" for line in _summarise_script_action(sub, id_map)
                )
        for sub in action.get("default") or []:
            lines.extend(f"otherwise → {line}" for line in _summarise_script_action(sub, id_map))
        return lines
    if "repeat" in action:
        inner = (action.get("repeat") or {}).get("sequence") or []
        if inner and isinstance(inner[0], dict):
            return [f"repeat: {line}" for line in _summarise_script_action(inner[0])]
        return ["repeat a sequence"]
    if "if" in action:
        out: list[str] = []
        for sub in action.get("then") or []:
            out.extend(_summarise_script_action(sub))
        return out or ["conditional action"]
    text = str(action)
    return [text if len(text) < 80 else f"{text[:77]}…"]


def _prettify_entity(entity_id: str) -> str:
    obj = entity_id.split(".", 1)[1] if "." in entity_id else entity_id
    return obj.replace("_", " ").strip() or entity_id


def _first_action_phrase(actions: Any, depth: int = 0) -> str:  # noqa: ANN401
    """'turn on front room big light' from the first real service call."""
    if depth > 4 or not isinstance(actions, list):
        return ""
    for act in actions:
        if not isinstance(act, dict):
            continue
        verb = act.get("action") or act.get("service")
        if isinstance(verb, str) and "." in verb:
            phrase = verb.split(".", 1)[1].replace("_", " ")
            entity: Any = None
            target = act.get("target")
            if isinstance(target, dict):
                entity = target.get("entity_id")
            if not entity and isinstance(act.get("data"), dict):
                entity = act["data"].get("entity_id")
            if isinstance(entity, list) and entity:
                entity = entity[0]
            if isinstance(entity, str) and entity:
                phrase = f"{phrase} {_prettify_entity(entity)}"
            return phrase
        if isinstance(act.get("choose"), list):
            for branch in act["choose"]:
                if isinstance(branch, dict):
                    phrase = _first_action_phrase(branch.get("sequence") or [], depth + 1)
                    if phrase:
                        return phrase
            continue
        for key in ("sequence", "then", "default"):
            phrase = _first_action_phrase(act.get(key), depth + 1)
            if phrase:
                return phrase
    return ""


def suggest_native_name(config: dict[str, Any]) -> str:
    """A meaningful short name derived from the automation itself (no LLM):
    'front room appletv paused → turn on front room big light'.

    Every recorded automation used to be named 'Recorded routine', so two of
    them were indistinguishable in Home Assistant. The caller falls back to
    that literal when nothing here matches.
    """
    triggers = config.get("triggers") or config.get("trigger") or []
    for trig in triggers if isinstance(triggers, list) else []:
        if not isinstance(trig, dict) or not isinstance(trig.get("entity_id"), str):
            continue
        subject = _prettify_entity(trig["entity_id"])
        to_state = trig.get("to")
        if isinstance(to_state, str) and to_state.strip():
            subject = f"{subject} {to_state.strip()}"
        verb = _first_action_phrase(config.get("actions") or config.get("action") or [])
        name = f"{subject} → {verb}" if verb else subject
        return name[:1].upper() + name[1:]
    return ""


def summarise_automation(config: dict[str, Any]) -> list[str]:
    """Human summary lines of a native automation config — the truth of it.

    Deterministic, from the stored (validated) config: PHIL9000 narrates the
    automation itself rather than quoting the model's claims.
    """
    lines: list[str] = []
    triggers = config.get("triggers", config.get("trigger", []))
    actions = config.get("actions", config.get("action", []))
    id_map: dict[str, str] = {}
    for trigger in triggers if isinstance(triggers, list) else []:
        if isinstance(trigger, dict):
            lines.append(_summarise_trigger(trigger))
            if trigger.get("id"):
                target = " ".join(
                    str(v)
                    for v in (trigger.get("entity_id"), trigger.get("to") or trigger.get("from"))
                    if v
                )
                id_map[str(trigger["id"])] = target or str(trigger["id"])
    for action in actions if isinstance(actions, list) else []:
        if isinstance(action, dict):
            lines.extend(_summarise_script_action(action, id_map))
    conditions = config.get("conditions", config.get("condition"))
    if isinstance(conditions, list):
        for condition in conditions:
            if isinstance(condition, dict) and condition.get("condition") == "time":
                parts = []
                if condition.get("after"):
                    parts.append(f"after {condition['after']}")
                if condition.get("before"):
                    parts.append(f"before {condition['before']}")
                if condition.get("weekday"):
                    parts.append("weekdays " + ",".join(str(w) for w in condition["weekday"]))
                if parts:
                    lines.append("only " + ", ".join(parts))
    return lines or ["(no steps could be summarised)"]


def direct_native_automation(session: RecordingSession) -> dict[str, Any]:
    """The no-LLM native configuration: exactly what was demonstrated.

    Actions land in the trigger bucket they were recorded in (the actions
    between trigger N and trigger N+1 belong to trigger N). When every
    trigger owns at least one, the demo was a toggle-pair → one `choose`
    branching on `trigger.to_state`; otherwise the actions replay flat after
    the triggers. Sensing-domain captures are skipped by state_to_action.
    """
    triggers: list[dict[str, Any]] = []
    for position, item in enumerate(session.triggers):
        trigger: dict[str, Any] = {
            "platform": "state",
            "entity_id": item.entity_id,
            "id": f"t{position + 1}",  # choose() branches on trigger.id
        }
        if item.to_state and not _looks_like_timestamp(item.to_state):
            trigger["to"] = item.to_state
        triggers.append(trigger)
    if not triggers:
        raise ValueError("no triggers captured")

    def _action_entry(item: RecordedItem) -> dict[str, Any] | None:
        action = state_to_action(item.entity_id, item.to_state)
        if action is None:
            return None
        entry: dict[str, Any] = {"action": f"{action.domain}.{action.service}"}
        if action.entity_id:
            entry["target"] = {"entity_id": action.entity_id}
        if action.data:
            entry["data"] = dict(action.data)
        return entry

    buckets: list[list[dict[str, Any]]] = [[] for _ in session.triggers]
    for item in session.actions:
        entry = _action_entry(item)
        if entry is None:
            continue
        index = 0
        for i, trigger_item in enumerate(session.triggers):
            if item.at >= trigger_item.at:
                index = i
        buckets[index].append(entry)

    paired = len(triggers) > 1 and all(buckets)
    if paired:
        branches = []
        for position, trigger_item in enumerate(session.triggers):
            bucket = buckets[position]
            conditions: list[dict[str, Any]]
            if trigger_item.to_state and not _looks_like_timestamp(trigger_item.to_state):
                conditions = [
                    {
                        "condition": "state",
                        "entity_id": trigger_item.entity_id,
                        "state": trigger_item.to_state,
                    }
                ]
            else:
                # A press timestamp (or any-change capture) cannot be matched
                # by state: HA sets trigger.id, so branch on that instead.
                conditions = [
                    {
                        "condition": "template",
                        "value_template": f"{{{{ trigger.id == 't{position + 1}' }}}}",
                    }
                ]
            branches.append({"conditions": conditions, "sequence": bucket})
        return {"triggers": triggers, "actions": [{"choose": branches}], "mode": "single"}

    actions: list[dict[str, Any]] = []
    for bucket in buckets:
        actions.extend(bucket)
    if not actions:
        raise ValueError(
            "no actions that can be replayed — record a controllable change "
            "(or describe one in the notes)"
        )
    return {"triggers": triggers, "actions": actions, "mode": "single"}


def build_recording_prompt(
    session: RecordingSession,
    *,
    message: str | None = None,
    known: list[Behaviour] | None = None,
) -> str:
    """Prompt for a first proposal (message=None) or a refinement turn."""
    parts = {
        "triggers": _format_items(session.triggers),
        "actions": _format_items(session.actions),
        "notes": session.notes.strip() or "(none)",
        "known": _format_known(list(known or ())),
    }
    if message is None:
        return LLM_JSON_OUTPUT_RULE + RECORD_PROMPT_TEMPLATE.format(**parts)
    conversation = (
        "\n".join(f"{turn['role']}: {turn['text']}" for turn in session.conversation) or "(none)"
    )
    return LLM_JSON_OUTPUT_RULE + RECORD_REFINE_TEMPLATE.format(
        proposal=json.dumps(session.proposal or {}, indent=1),
        conversation=conversation,
        message=message.strip(),
        **parts,
    )


def build_behaviour_refine_prompt(behaviour: Behaviour, message: str) -> str:
    """Prompt to apply the user's wording to an already-created automation.

    Unlike the in-card refine (which still sees the raw demonstration), the
    creation cleared the session — the behaviour's own definition is all the
    context that survives, so that is what the model edits.
    """
    return LLM_JSON_OUTPUT_RULE + RECORDED_REFINE_TEMPLATE.format(
        proposal=json.dumps(behaviour_definition_json(behaviour), indent=1),
        message=message.strip(),
    )


# -- reply parsing -------------------------------------------------------------


@dataclass(slots=True)
class ProposalResult:
    """A validated proposal, plus why parts of the reply were dropped.

    ``proposal`` is None when nothing usable survived validation (the caller
    reports that to the user — guardrail drops are never silent).
    """

    proposal: dict[str, Any] | None = None
    dropped: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _parse_hhmm(value: object) -> time | None:
    if not isinstance(value, str):
        return None
    try:
        return time.fromisoformat(value.strip())
    except ValueError:
        return None


def _clamp_int(value: object, *, default: int, low: int, high: int) -> int:
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def parse_automation_reply(text: str, session: RecordingSession) -> ProposalResult | None:
    """Validate the LLM's automation proposal against what was recorded.

    Guardrails: steps may only use entities the user actually recorded as
    triggers (hallucinated steps are dropped with a reason), actions must be
    well-formed service calls, and time/weekday/gap/cooldown values are
    clamped. Guardrail corrections and drops are appended to the reply as
    "[actual: …]" so the reply details the stored automation, not the
    request. Returns None when the reply carries no JSON at all (an agent
    failure, not an empty proposal).
    """
    payload = extract_reply_json(text)
    if not isinstance(payload, dict):
        return None
    result = ProposalResult()

    trigger_states: dict[str, list[str]] = {}
    for item in session.triggers:
        trigger_states.setdefault(item.entity_id, []).append(item.to_state)

    steps: list[dict[str, Any]] = []
    raw_steps = payload.get("steps")
    for step in raw_steps if isinstance(raw_steps, list) else []:
        if not isinstance(step, dict):
            result.dropped.append(("a step", "was not an object"))
            continue
        entity_id = str(step.get("entity_id", "")).strip().lower()
        to_state = step.get("to_state")
        if not is_valid_entity_id(entity_id):
            result.dropped.append((f"step {entity_id or '?'}", "malformed entity id"))
            continue
        if entity_id not in trigger_states:
            result.dropped.append(
                (f"step {entity_id}", "entity was not recorded as a trigger — refusing it")
            )
            continue
        if not isinstance(to_state, str) or not to_state:
            result.dropped.append((f"step {entity_id}", "missing to_state"))
            continue
        if to_state == ANY_CHANGE:
            pass  # explicit any-change (input_button helpers, sensors)
        elif any(_looks_like_timestamp(s) for s in trigger_states[entity_id]):
            # A press timestamp never recurs: an exact to_state could match no
            # future press, so the step is forced to any-change.
            to_state = ANY_CHANGE
            result.warnings.append(
                f"step {entity_id}: recorded state is a press timestamp — "
                "made it an any-change step"
            )
        elif to_state not in trigger_states[entity_id]:
            result.warnings.append(
                f"step {entity_id}={to_state} differs from the recorded state(s) "
                f"{'/'.join(trigger_states[entity_id])} — kept as proposed"
            )
        gap_raw = step.get("max_gap_seconds")
        gap = _clamp_int(gap_raw, default=300, low=5, high=86400)
        try:
            gap_number = int(str(gap_raw).strip())
            if gap != gap_number:
                result.warnings.append(
                    f"step {entity_id}: max_gap_seconds {gap_number} is outside "
                    f"the allowed 5–86400 s, kept {gap}"
                )
        except (TypeError, ValueError):
            pass  # missing/invalid: the default applies, nothing asked-for is lost
        steps.append(
            {
                "entity_id": entity_id,
                "to_state": to_state,
                "max_gap_seconds": gap,
            }
        )

    action_entities = {item.entity_id for item in session.actions}
    actions: list[dict[str, Any]] = []
    raw_actions = payload.get("actions")
    for action in raw_actions if isinstance(raw_actions, list) else []:
        if not isinstance(action, dict):
            result.dropped.append(("an action", "was not an object"))
            continue
        domain = str(action.get("domain", "")).strip().lower()
        service = str(action.get("service", "")).strip().lower()
        entity_id = str(action.get("entity_id", "")).strip().lower()
        label = f"action {domain}.{service}"
        if not _NAME_RE.match(domain) or not _NAME_RE.match(service):
            result.dropped.append((label or "an action", "domain/service must be lowercase names"))
            continue
        if entity_id and not is_valid_entity_id(entity_id):
            result.dropped.append((label, f"malformed entity id {entity_id}"))
            continue
        data = action.get("data")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            result.dropped.append((label, "data must be an object"))
            continue
        if entity_id and entity_id not in action_entities:
            # Legitimate when the notes asked for it (e.g. "also lock the door"),
            # surprising otherwise — visible either way.
            result.warnings.append(f"{label} targets {entity_id}, which was not recorded")
        actions.append({"domain": domain, "service": service, "entity_id": entity_id, "data": data})

    time_start = _parse_hhmm(payload.get("time_start"))
    time_end = _parse_hhmm(payload.get("time_end"))
    if time_start is None or time_end is None:
        time_start = time_end = None

    weekdays: list[int] = []
    raw_days = payload.get("weekdays")
    for day in raw_days if isinstance(raw_days, list) else []:
        try:
            number = int(day)  # type: ignore[call-overload]
        except (TypeError, ValueError):
            continue
        if 1 <= number <= 7 and number not in weekdays:
            weekdays.append(number)

    if not steps:
        # Without a usable step the proposal can never detect anything: hand
        # the drops back so the caller can tell the model (and user) why.
        result.dropped.append(("<whole proposal>", "no valid steps from the recorded triggers"))
        return result

    # Clamps silently lose the model's numbers — a refine that asks for a
    # 10-second cooldown would otherwise store 30 and never say so. Surface
    # each correction as a warning; the passes log them.
    cooldown = 3600
    cooldown_raw = payload.get("cooldown_seconds")
    try:
        cooldown_number = int(str(cooldown_raw).strip())
        cooldown = _clamp_int(cooldown_raw, default=3600, low=30, high=86400)
        if cooldown != cooldown_number:
            result.warnings.append(
                f"cooldown_seconds {cooldown_number} is outside the allowed "
                f"30–86400 s, kept {cooldown}"
            )
    except (TypeError, ValueError):
        pass  # missing/invalid: the default applies, nothing asked-for is lost

    result.proposal = {
        "name": (str(payload.get("name", "")).strip() or "Recorded routine")[:120],
        "description": str(payload.get("description", "")).strip()[:500],
        "steps": steps,
        "weekdays": sorted(weekdays),
        "time_start": time_start.isoformat(timespec="minutes") if time_start else None,
        "time_end": time_end.isoformat(timespec="minutes") if time_end else None,
        "cooldown_seconds": cooldown,
        "actions": actions,
        "reply": str(payload.get("reply", "")).strip()[:500],
    }
    # Ground the reply in the actual definition: the model describes what it
    # did for its REQUEST, but the guardrails may have corrected it (a
    # 10-second cooldown stores 30) or refused extras (an entity that was
    # never demonstrated). The reply travels as the word of record — the
    # recording card, the created-automation note and the log quotes — so it
    # must detail the stored automation, not the request.
    grounding = result.warnings + [f"{what} dropped, {why}" for what, why in result.dropped]
    if grounding:
        reply = str(result.proposal.get("reply") or "").strip()
        detail = "; ".join(grounding)
        result.proposal["reply"] = (
            f"{reply} [actual: {detail}]" if reply else f"[actual: {detail}]"
        )[:900]
    return result


# -- creating the behaviour ------------------------------------------------------


def proposal_to_behaviour(proposal: dict[str, Any], behaviour_id: str | None = None) -> Behaviour:
    """Build the behaviour the user creates from a recording proposal.

    ``behaviour_id`` keeps a pending candidate's identity across refines and
    when confirming it from the behaviour list; None mints a fresh id.
    """
    steps = [
        BehaviourStep(
            entity_id=step["entity_id"],
            to_state=step["to_state"],
            max_gap_seconds=_clamp_int(step.get("max_gap_seconds"), default=300, low=5, high=86400),
        )
        for step in proposal.get("steps", [])
    ]
    actions = [
        BehaviourAction(
            domain=action["domain"],
            service=action["service"],
            entity_id=action.get("entity_id", ""),
            data=dict(action.get("data") or {}),
        )
        for action in proposal.get("actions", [])
    ]
    return Behaviour(
        id=behaviour_id or f"{BEHAVIOUR_ID_PREFIX}{uuid.uuid4().hex[:12]}",
        name=str(proposal.get("name") or "Recorded routine")[:120],
        description=str(proposal.get("description") or ""),
        steps=steps,
        actions=actions,
        weekdays=set(int(day) for day in proposal.get("weekdays") or []),
        time_start=_parse_hhmm(proposal.get("time_start")),
        time_end=_parse_hhmm(proposal.get("time_end")),
        confidence=1.0,
        status=BehaviourStatus.CONFIRMED,
        cooldown_seconds=_clamp_int(
            proposal.get("cooldown_seconds"), default=3600, low=30, high=86400
        ),
    )


def behaviour_definition_json(behaviour: Behaviour) -> dict[str, Any]:
    """Render an existing behaviour as the proposal JSON the prompts edit."""
    return {
        "name": behaviour.name,
        "description": behaviour.description,
        "steps": [
            {
                "entity_id": step.entity_id,
                "to_state": step.to_state,
                "max_gap_seconds": step.max_gap_seconds,
            }
            for step in behaviour.steps
        ],
        "weekdays": sorted(behaviour.weekdays),
        "time_start": behaviour.time_start.strftime("%H:%M") if behaviour.time_start else None,
        "time_end": behaviour.time_end.strftime("%H:%M") if behaviour.time_end else None,
        "cooldown_seconds": behaviour.cooldown_seconds,
        "actions": [
            {
                "domain": a.domain,
                "service": a.service,
                "entity_id": a.entity_id,
                "data": dict(a.data),
            }
            for a in behaviour.actions
        ],
    }


def refine_session_from_behaviour(behaviour: Behaviour) -> RecordingSession:
    """A guardrail stand-in for refining a created automation.

    ``parse_automation_reply`` validates steps against the recorded triggers
    and actions against the captured entities. Refining an already-created
    automation has no session left, so the behaviour's own definition plays
    that role: its steps are the only allowed trigger entities (with their
    target states) and its action entities the allowed action targets.
    """
    session = RecordingSession()
    now = datetime.now(UTC)
    session.triggers = [
        RecordedItem(entity_id=step.entity_id, from_state=None, to_state=step.to_state, at=now)
        for step in behaviour.steps
    ]
    session.actions = [
        RecordedItem(entity_id=a.entity_id, from_state=None, to_state="", at=now)
        for a in behaviour.actions
        if a.entity_id
    ]
    return session


def apply_refined_definition(target: Behaviour, revised: Behaviour) -> None:
    """Copy the LLM's revised definition onto a created automation.

    Unlike the nightly ``_apply_update`` (candidates only, actions
    user-owned), this is for automations the user confirmed from a
    recording: the demonstration is theirs, so the model owns the whole
    definition — steps, actions, timing, cooldown. The user's rename
    (custom_name) still wins.
    """
    target.steps = revised.steps
    target.actions = revised.actions
    target.weekdays = revised.weekdays
    target.time_start = revised.time_start
    target.time_end = revised.time_end
    target.cooldown_seconds = revised.cooldown_seconds
    if not target.custom_name and revised.name:
        target.name = revised.name
    if revised.description:
        target.description = revised.description


# States whose replay needs a per-domain service name (everything else maps to
# turn_on/turn_off). The direct (no-LLM) save handles only what can be derived
# mechanically; anything fancier is the Propose button's job.
_DOMAIN_STATE_SERVICES: dict[str, dict[str, str]] = {
    "cover": {"open": "open_cover", "closed": "close_cover"},
    "lock": {"locked": "lock", "unlocked": "unlock"},
    "media_player": {
        "playing": "media_play",
        "paused": "media_pause",
        "idle": "media_pause",
        "standby": "turn_standby",
    },
}


def state_to_action(entity_id: str, to_state: str) -> BehaviourAction | None:
    """Best mechanical service call to bring entity_id to to_state (None if none)."""
    domain = entity_id.partition(".")[0]
    if domain in SENSING_DOMAINS:
        # No service can push a sensor back to a value — even an on/off
        # binary state (binary_sensor.turn_on does not exist). Guards
        # sessions recorded before action capture learned to skip these.
        return None
    if domain == "input_button":
        # A helper button's state is the press time: replaying it means pressing.
        return BehaviourAction(domain=domain, service="press", entity_id=entity_id)
    service = _DOMAIN_STATE_SERVICES.get(domain, {}).get(to_state)
    if service is None:
        service = {"on": "turn_on", "off": "turn_off"}.get(to_state)
    if service is None:
        return None
    return BehaviourAction(domain=domain, service=service, entity_id=entity_id)


def direct_behaviour(session: RecordingSession) -> Behaviour:
    """No-LLM conversion: recorded triggers→steps (observed gaps), actions→services.

    Raises ValueError naming what cannot be replayed mechanically, so the
    panel can point the user at Propose instead.
    """
    if not session.triggers:
        raise ValueError("record at least one trigger first")
    problems = [
        f"{item.entity_id} → {item.to_state!r}"
        for item in session.actions
        if state_to_action(item.entity_id, item.to_state) is None
    ]
    if problems:
        raise ValueError(
            "cannot replay "
            + ", ".join(problems)
            + " mechanically — connect an LLM agent in PHIL9000's settings to "
            "generalise this recording"
        )
    if not session.actions:
        raise ValueError(
            "record at least one action first (or connect an LLM agent to use Propose)"
        )

    steps: list[BehaviourStep] = []
    previous: datetime | None = None
    for item in session.triggers:
        if previous is None:
            gap = 300  # the engine ignores the first step's gap
        else:
            observed = round((item.at - previous).total_seconds())
            gap = max(60, min(observed * 2, 3600))  # the observed rhythm, with slack
        # Press-timestamp states never recur: record them as any-change.
        to_state = ANY_CHANGE if _looks_like_timestamp(item.to_state) else item.to_state
        steps.append(
            BehaviourStep(entity_id=item.entity_id, to_state=to_state, max_gap_seconds=gap)
        )
        previous = item.at

    actions = [state_to_action(item.entity_id, item.to_state) for item in session.actions]
    trail = " → ".join(f"{s.entity_id}={s.to_state}" for s in steps)
    notes = session.notes.strip()
    return Behaviour(
        id=f"{BEHAVIOUR_ID_PREFIX}{uuid.uuid4().hex[:12]}",
        name="Recorded routine",
        description=(f"Recorded: {trail}" + (f". Notes: {notes}" if notes else ""))[:500],
        steps=steps,
        actions=[action for action in actions if action is not None],
        confidence=1.0,
        status=BehaviourStatus.CONFIRMED,
    )
