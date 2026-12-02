"""Compile a learned Behaviour into a native Home Assistant automation config.

Part of the native-automation migration (docs/native-automations-migration.md,
decision amendment 2026-11-29): learned patterns all have ONE shape — ordered
steps with gap limits, an optional weekday set and time window, and a flat
action list — so the translation to automation YAML is mechanical and stays
pure Python (AGENTS.md: LLM for discovery, Python for execution). Since
v0.20.0 recorded demonstrations compile the same way: the teaching is
copied, never authored, on either route.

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
  A LEGACY button press (no entity at all — the synthesized ``event.*`` id
  from presses.py) instead compiles to its device-trigger config copied
  verbatim from the live press map; a press whose (entity, kind) is unknown
  or sits in an earlier step is refused rather than aimed at a dead name.
- ``to_state == "*"`` (any-change steps: input_button helpers, sensors whose
  state never repeats) compiles to a state trigger with no ``to:`` and no
  equality condition. Attribute-only changes fire too — an accepted
  approximation, matching how the Recorded prompt teaches buttons.
- Weekdays and the time window become one ``condition: time``. The engine
  applies them to the FIRST step; the condition evaluates at trigger (last
  step) time — sequences are minutes long, windows hours, so the edge cases
  differ only at the window boundary.
- Re-trigger overlap is prevented by ``mode: single`` with ``max_exceeded:
  silent``. The retired engine's ``cooldown_seconds`` had no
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

from collections.abc import Mapping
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
from .presses import is_event_entity, jinja_str

_NOTIFICATION_ID_PREFIX = "phil9000-detected-"


@dataclass(slots=True)
class CompiledPattern:
    """The automation config plus notes worth showing alongside a preview."""

    config: dict[str, Any]
    notes: list[str] = field(default_factory=list)


def _state_check(step: BehaviourStep) -> str | None:
    """The Jinja expression asserting the step's expected state still holds.

    ``None`` for any-change steps. Event steps check the ``event_type``
    attribute because their state is a timestamp, not the press type.
    """
    if step.to_state == "*":
        return None
    if is_event_entity(step.entity_id):
        return f"state_attr('{step.entity_id}', 'event_type') == {jinja_str(step.to_state)}"
    return f"states['{step.entity_id}'].state == {jinja_str(step.to_state)}"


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


def compile_behaviour(
    behaviour: Behaviour,
    *,
    press_triggers: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> CompiledPattern:
    """Translate one Behaviour into an automation config mapping.

    ``press_triggers`` is the live device-trigger press map (see
    device_triggers): a last-step press whose (entity, kind) appears there
    compiles to that trigger config copied verbatim — the synthesized
    ``event.*`` id has no entity, so no state trigger aimed at it could
    ever fire. Raises ``ValueError`` when the pattern cannot be expressed
    natively — a sequence that expects two different states of the same
    entity cannot be checked from the current state machine (the older
    expectation is invisible once the entity has moved), and a PRESSED
    button in an EARLIER step is the same problem one level up: no native
    condition asks "was the button pressed in the last five minutes".
    Creating something silently wrong is worse than refusing.
    """
    steps = behaviour.steps
    if not steps:
        raise ValueError("this pattern has no steps to compile")
    if any(not step.entity_id for step in steps):
        raise ValueError("this pattern has a step without an entity")

    last = steps[-1]
    earlier = steps[:-1]
    notes: list[str] = []
    triggers_map: Mapping[tuple[str, str], Mapping[str, Any]] = press_triggers or {}
    synthesized = {entity_id for entity_id, _kind in triggers_map}

    # A legacy press before the trigger step cannot be conditioned on (see
    # docstring). Native event entities are exempt — they own real state
    # rows whose last_changed the existing template conditions already read.
    for step in earlier:
        if step.entity_id in synthesized:
            raise ValueError(
                f"{step.entity_id} is a button press earlier in the sequence — a native "
                "automation cannot see a past button press — dismiss it, or teach "
                "this via Record instead"
            )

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

    press_config = triggers_map.get((last.entity_id, last.to_state))
    if press_config is None and last.entity_id in synthesized:
        # The id proves itself legacy: no entity exists, and no config was
        # observed for this kind — the dead state trigger must not compile.
        raise ValueError(
            f"{last.entity_id} is a legacy button press this build has no device "
            "trigger for (the device changed or the kind is unknown) — press the "
            "button once while recording armed, or let the nightly rebuild"
        )
    if press_config is not None:
        # The subtype/kinds filter inside the device trigger IS the press
        # kind: no `to:`, no event_type condition (trigger.to_state does
        # not even exist for a device trigger).
        trigger: dict[str, Any] = dict(press_config)
    else:
        trigger = {
            "platform": "state",
            "entity_id": last.entity_id,
        }
        if last.to_state != "*" and not is_event_entity(last.entity_id):
            trigger["to"] = last.to_state

    conditions: list[dict[str, Any]] = []
    if press_config is None and last.to_state != "*" and is_event_entity(last.entity_id):
        # The trigger fires on any press of this entity; require the type.
        # When the entity is removed HA fires with to_state
        # None, so the attribute read is guarded — without it every firing
        # after an entity removal errored.
        conditions.append(
            {
                "condition": "template",
                "value_template": (
                    "{{ trigger.to_state is not none and trigger.to_state.attributes.event_type"
                    f" == {jinja_str(last.to_state)}"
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
