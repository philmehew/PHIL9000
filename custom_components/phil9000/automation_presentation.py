"""Human-readable views of an automation config (split from recording.py, 2.4).

``summarise_automation`` and ``suggest_native_name`` are panel presentation
consumed by websocket_api, analysis, learned and the passes — everyone's
dependency, which is how recording.py outgrew its name. Pure
Python: config dicts in, strings out (purity guard).
"""

from __future__ import annotations

import json
import re
from typing import Any

from .const import SUMMARY_FALLBACK_LIMIT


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
        # 0 is a legitimate threshold and falsy: test for
        # presence, not truthiness, or "above: 0" renders edgeless.
        above, below = trigger.get("above"), trigger.get("below")
        edge = "above" if above is not None else ("below" if below is not None else "")
        value = above if above is not None else (below if below is not None else "?")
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
        # "event_data:" with no value in YAML loads as None, not missing
        # — or {} keeps the summary renderable.
        fired = (trigger.get("event_data") or {}).get("type", to_state)
        return f"when {entity} fires {fired}" if fired else f"when {entity} fires"
    return f"custom trigger ({platform})"


_BRANCH_LITERAL = re.compile(
    r"(?:trigger\.to_state\.state|trigger\.id|trigger\.to_state\.attributes\.event_type)"
    r"\s*==\s*['\"]([^'\"]+)['\"]"
)


def _branch_label(condition: Any, id_map: dict[str, str] | None) -> str:
    """Short human label for one choose branch condition.

    The three shapes PHIL9000 actually emits: ``trigger.to_state.state ==
    'x'`` (the model's toggle idiom), ``trigger.id == 'tN'`` (direct builds)
    and the press branch ``trigger.to_state.attributes.event_type == 'x'``.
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

    Recorded routines all default to 'Recorded routine', which is
    indistinguishable in Home Assistant as soon as two exist. The caller
    falls back to that literal when nothing here matches.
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


def summary_fallback(config: dict[str, Any]) -> str:
    """The one-line description a row uses when nobody wrote one (3.4):
    the joined summary, capped at SUMMARY_FALLBACK_LIMIT."""
    return "; ".join(summarise_automation(config))[:SUMMARY_FALLBACK_LIMIT]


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
