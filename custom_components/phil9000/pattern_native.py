"""Compile a learned Behaviour into a native Home Assistant automation config.

Phase 3 of the native-automation migration (docs/native-automations-migration.md,
decision amendment 2026-11-29): learned patterns all have ONE shape — ordered
steps with gap limits, an optional weekday set and time window, and a flat
action list — so the translation to automation YAML is mechanical and stays
pure Python (AGENTS.md: LLM for discovery, Python for execution). Recorded
demonstrations keep the LLM-written-YAML path, where the shapes vary and
``choose`` branches matter.

Encoding (fidelity notes included):

- The automation triggers on the LAST step; each earlier step becomes a
  template condition on its current state plus an ordering/gap chain against
  the next step's ``last_changed`` anchored at the trigger. This approximates
  the engine's partial-match semantics with the state as it stands when the
  trigger fires: a step whose entity moved on to another state in the
  meantime fails the equality check, matching the engine's "sequence broke".
- Event entities (buttons, remotes): the entity's *state* is the last-fire
  timestamp and the press type lives in the ``event_type`` attribute, so a
  press step is a state trigger with no ``to:`` plus an ``event_type``
  comparison — repeated presses of the same type change the state and fire,
  unlike a ``to:`` match on the type string (which is never the state).
- ``to_state == "*"`` (any-change steps: input_button helpers, sensors whose
  state never repeats) compiles to a state trigger with no ``to:`` and no
  equality condition. Attribute-only changes fire too — an accepted
  approximation, matching how the Recorded prompt teaches buttons.
- Weekdays and the time window become one ``condition: time``. The engine
  applies them to the FIRST step; the condition evaluates at trigger (last
  step) time — sequences are minutes long, windows hours, so the edge cases
  differ only at the window boundary.
- Re-trigger overlap is prevented by ``mode: single`` with ``max_exceeded:
  silent``. The retired engine's ``cooldown_seconds`` (refactor 1.4) had no
  HA equivalent: a re-pattern can fire again once a run has finished.
  Accepted.
- A candidate with no actions gets a ``persistent_notification.create`` so
  creating is always safe and visibly proves the pattern fires; the user
  Refines the automation to real actions afterwards.

The returned dict carries no ``id``/``alias``/``description`` — the caller
sets those, and ``automation_validate.validate_native_automation`` runs on
the result like on every other proposal.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .const import (
    NO_ACTIONS_NOTE,
    PLACEHOLDER_SERVICE,
    truncate_description,
    truncate_name,
    weekday_name,
)
from .models import Behaviour, BehaviourStep, action_to_script_call

_EVENT_DOMAIN = "event"
_NOTIFICATION_ID_PREFIX = "phil9000-detected-"


@dataclass(slots=True)
class CompiledPattern:
    """The automation config plus notes worth showing alongside a preview."""

    config: dict[str, Any]
    notes: list[str] = field(default_factory=list)


def _is_event_step(step: BehaviourStep) -> bool:
    return step.entity_id.startswith(_EVENT_DOMAIN + ".")


def _jinja_str(value: str) -> str:
    """One state value as a Jinja string literal, safe whatever it holds.

    Review #5 F7: the templates used to interpolate the state into a
    single-quoted literal, so a to_state carrying an apostrophe (a real one:
    a media_player source "Bob's Phone") closed the literal early — the
    compiled template either failed to parse or, worse, quietly changed
    meaning. json.dumps emits a double-quoted literal escaping " and \\
    (the escapes Jinja's own string syntax understands); entity ids need no
    treatment because every caller whitelists them through
    subscriptions.is_valid_entity_id.
    """
    return json.dumps(value, ensure_ascii=False)


def _state_check(step: BehaviourStep) -> str | None:
    """The Jinja expression asserting the step's expected state still holds.

    ``None`` for any-change steps. Event steps check the ``event_type``
    attribute because their state is a timestamp, not the press type.
    """
    if step.to_state == "*":
        return None
    if _is_event_step(step):
        return f"state_attr('{step.entity_id}', 'event_type') == {_jinja_str(step.to_state)}"
    return f"states['{step.entity_id}'].state == {_jinja_str(step.to_state)}"


def _step_condition(step: BehaviourStep, next_step: BehaviourStep) -> str:
    """Template body for one earlier step: state held + order + gap.

    The step must have settled no later than the NEXT step's change (the
    chain anchor — ``next_step`` may be the trigger step itself: at
    condition time its current ``last_changed`` is the firing) and within
    the next step's ``max_gap_seconds`` (the gap belongs to the step being
    arrived at, per ``BehaviourStep``).
    """
    parts: list[str] = []
    check = _state_check(step)
    if check is not None:
        parts.append(check)
    anchor = f"states['{next_step.entity_id}'].last_changed"
    changed = f"({anchor} - states['{step.entity_id}'].last_changed)"
    parts.append(f"{changed} >= timedelta(0)")
    parts.append(f"{changed} <= timedelta(seconds={next_step.max_gap_seconds})")
    return "{{\n  " + "\n  and ".join(parts) + "\n}}"


def compile_behaviour(behaviour: Behaviour) -> CompiledPattern:
    """Translate one Behaviour into an automation config mapping.

    Raises ``ValueError`` when the pattern cannot be expressed natively —
    a sequence that expects two different states of the same entity cannot
    be checked from the current state machine (the older expectation is
    invisible once the entity has moved), and creating something silently
    wrong is worse than refusing.
    """
    steps = behaviour.steps
    if not steps:
        raise ValueError("this pattern has no steps to compile")
    if any(not step.entity_id for step in steps):
        raise ValueError("this pattern has a step without an entity")

    last = steps[-1]
    earlier = steps[:-1]
    notes: list[str] = []

    # Same entity expected in two different states: the earlier expectation
    # is uncheckable once the entity sits in the later one.
    expectations: dict[str, str] = {last.entity_id: last.to_state}
    for step in earlier:
        known = expectations.get(step.entity_id)
        if known is not None and "*" not in (known, step.to_state) and known != step.to_state:
            raise ValueError(
                f"this pattern expects {step.entity_id} in two states "
                f"('{step.to_state}' earlier, '{known}' later); a native "
                "automation cannot see the earlier one — dismiss it, or teach "
                "the equivalent automation via Record"
            )
        expectations.setdefault(step.entity_id, step.to_state)

    trigger: dict[str, Any] = {
        "platform": "state",
        "entity_id": last.entity_id,
    }
    if last.to_state != "*" and not _is_event_step(last):
        trigger["to"] = last.to_state

    conditions: list[dict[str, Any]] = []
    if last.to_state != "*" and _is_event_step(last):
        # The trigger fires on any press of this entity; require the type.
        # Review #5 F7: when the entity is removed HA fires with to_state
        # None, so the attribute read is guarded — without it every firing
        # after an entity removal errored.
        conditions.append(
            {
                "condition": "template",
                "value_template": (
                    "{{ trigger.to_state is not none and trigger.to_state.attributes.event_type"
                    f" == {_jinja_str(last.to_state)}"
                    " }}"
                ),
            }
        )
    for index, step in enumerate(earlier):
        following = earlier[index + 1] if index + 1 < len(earlier) else last
        conditions.append(
            {"condition": "template", "value_template": _step_condition(step, following)}
        )

    time_condition: dict[str, Any] = {"condition": "time"}
    if behaviour.weekdays:
        # Defensive: a stray out-of-range day (a hand-built 0 would index to
        # "sun", an 8 would IndexError) is dropped rather than misfired. Loaded
        # rows are already coerced in Behaviour.from_dict.
        time_condition["weekday"] = [
            name for day in sorted(behaviour.weekdays) if (name := weekday_name(day))
        ]
    # HA's time condition accepts `after` and/or `before` independently, so a
    # one-sided bound compiles one-sided. Requiring both (the old `and`) dropped
    # a single bound entirely — an after-only pattern then fired around the
    # clock, the opposite of what was learned.
    if behaviour.time_start:
        time_condition["after"] = behaviour.time_start.strftime("%H:%M")
    if behaviour.time_end:
        time_condition["before"] = behaviour.time_end.strftime("%H:%M")
    if len(time_condition) > 1:
        conditions.append(time_condition)

    actions: list[dict[str, Any]] = []
    for action in behaviour.actions:
        actions.append(action_to_script_call(action))
    if not actions:
        title = f"PHIL9000: {behaviour.name}"
        message = (behaviour.description or behaviour.name) + " just happened."
        actions.append(
            {
                # The validator tolerates exactly PLACEHOLDER_SERVICE (and HA
                # may not even have persistent_notification loaded): compile
                # with the shared constants so the compiler's own output can
                # never drift from the rule that gates it.
                "action": PLACEHOLDER_SERVICE,
                "data": {
                    "title": truncate_name(title),
                    "message": truncate_description(message),
                    "notification_id": f"{_NOTIFICATION_ID_PREFIX}{behaviour.id}",
                },
            }
        )
        notes.append(NO_ACTIONS_NOTE)

    config: dict[str, Any] = {
        "triggers": [trigger],
        "conditions": conditions,
        "actions": actions,
        "mode": "single",
        "max_exceeded": "silent",
    }
    return CompiledPattern(config=config, notes=notes)
