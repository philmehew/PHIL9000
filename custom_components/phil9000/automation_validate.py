"""Validation of LLM-written native automation configs.

Two layers, in deliberate order:

1. **HA validates the config** (structure, trigger schemas, script actions)
   with HA's own validator — done in the writer before anything is written.
2. **This module validates what HA cannot know**: every entity the automation
   references must be one the household actually demonstrated or observes.
   A hallucinated entity must fail loudly, exactly like the behaviour-model
   guardrails refused hallucinated steps.

Pure module — no Home Assistant imports. The service registry arrives as a
callable, so tests run without a running HA.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .const import PLACEHOLDER_SERVICE, weekday_name
from .presses import is_event_entity
from .subscriptions import ENTITY_ID_CORE, is_valid_entity_id

# Canonical entity-id shape for embedded template scanning: the ONE core from
# subscriptions (same source is_valid_entity_id compiles), so the template
# regexes can never drift looser.
_ENTITY_CORE = ENTITY_ID_CORE

# Case-insensitive ``domain.service`` shape: catches hallucinated spellings
# the lowercase entity-id regex would let escape every check.
_SERVICE_SHAPE_RE = re.compile(r"[A-Za-z0-9_]+\.[A-Za-z0-9_]+")

# Keys that would target anything other than the demonstrated entities.
_TARGETING_KEYS = ("device_id", "area_id", "floor_id", "label_id")

# Script-action keys carrying a `domain.service` value (HA accepts both the
# legacy `service` and the new `action` spellings).
_SERVICE_KEYS = ("service", "action")

# Script verbs that look dotted but are not services.
_NON_SERVICES = ("delay", "wait_template", "wait_for_trigger", "repeat", "stop")

_MAX_CHARS = 10000
# HA's time triggers/conditions take 3-letter weekday strings; small models
# like to hand over ISO integers (1=Mon…7=Sun) — normalise, never refuse
# (the names come from const.WEEKDAY_NAMES, shared with the compiler).
_MAX_TRIGGERS = 50
_MAX_ACTIONS = 100
# Templates may quote with single OR double quotes (both are common LLM output);
# matching only one would let a hallucinated entity in the other style skip the
# whitelist scan entirely. Each captures one entity id in group 1.
_STATE_IN_TEMPLATE_RE = re.compile(rf"""states?\(\s*['"]({_ENTITY_CORE})['"]\s*\)""")
# ``states['sensor.x'].last_changed`` — the subscript form the pattern
# compiler emits (and models write): the attribute access needs it, so the
# whitelist scan must know the shape or a hallucinated entity would slip
# through the template check.
_STATE_SUBSCRIPT_RE = re.compile(rf"""states\[\s*['"]({_ENTITY_CORE})['"]\s*\]""")
# ``state_attr('sensor.x', 'attr')``: one entity id, one attribute name.
_STATE_ATTR_RE = re.compile(rf"""state_attr\(\s*['"]({_ENTITY_CORE})['"]""")
# `trigger.to_state == 'paused'` (without `.state`) compares a State object to
# a string: HA's State has no string __eq__, so it is ALWAYS false and the
# branch is silently dead. Models copy this from half-correct docs — refuse it
# loudly so the repair retry fixes it. `trigger.to_state.state ==` is safe:
# the regex requires the comparison immediately after `to_state`.
_BARE_TO_STATE_RE = re.compile(r"trigger\.to_state\s*(?:==|!=)")


def _trigger_shape_errors(node: Any, path: str, errors: list[str]) -> None:
    """Refuse trigger shapes that can never fire, wherever they sit.

    Two dead shapes from the 2026-12-01 live incident, both reachable the
    moment a demonstration names an ``event.*`` entity:

    * ``platform: event`` — models address the bus by an entity's slug
      (``event_type: beehive_button_action``), but HA event entities report
      on the generic ``event`` bus event: an entity-named event never fires.
      PHIL9000 never compiles bus-event triggers.
    * ``to:`` on an ``event.*`` state trigger — that entity's state is the
      last firing's timestamp, so a press-kind string can never match it
      (presses.is_event_entity owns the rule; the press kind lives in the
      ``event_type`` state attribute).
    """
    if isinstance(node, dict):
        platform = node.get("platform", node.get("trigger"))
        if platform == "device" and (
            not str(node.get("device_id", "") or "").strip()
            or not str(node.get("type", "") or "").strip()
        ):
            errors.append(
                f"{path}: a platform: device trigger needs a device_id and a type — "
                "copy the recorded trigger config verbatim, never invent one"
            )
        if platform == "event":
            errors.append(
                f"{path}: platform event is refused — a button is triggered with "
                "platform: state on its event.* entity and NO `to:`; read the press "
                "from trigger.to_state.attributes.event_type "
                "(an entity-named bus event can never fire)"
            )
        if platform == "state" and "to" in node:
            entities = node.get("entity_id")
            for entity in entities if isinstance(entities, list) else [entities]:
                if isinstance(entity, str) and is_event_entity(entity.strip()):
                    errors.append(
                        f"{path}: `to:` can never match an event.* trigger — its state "
                        "is the press timestamp; drop `to:` and branch on "
                        "trigger.to_state.attributes.event_type"
                    )
        for key, value in node.items():
            _trigger_shape_errors(value, f"{path}.{key}" if path else str(key), errors)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _trigger_shape_errors(item, f"{path}[{index}]", errors)


@dataclass(slots=True)
class NativeValidation:
    """Result of validating one automation config."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    # True when PHIL9000 adjusted the config during normalisation (e.g.
    # defaulting `mode`), so the caller can ground what it shows the user.
    adjusted: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors


# A candidate with no actions compiles a persistent_notification.create so
# creating is always safe (see pattern_native). When that service is not
# installed the failure is not a defect of the pattern — both authoring paths
# tolerate it and let Create re-validate against the live registry. Matching is
# on the exact "service … does not exist" phrase, not a bare substring, so an
# unrelated error that happens to name the service is never silently forgiven.


def report_tolerates_placeholder(report: NativeValidation) -> bool:
    """True when every error is solely the placeholder service being absent.

    The one rule both ``learned.build_behaviour_draft`` and the LLM author
    pass share, so the tolerance can never drift between the two routes.
    """
    return bool(report.errors) and all(
        f"service {PLACEHOLDER_SERVICE} does not exist" in error for error in report.errors
    )


def _drop_trigger_duplicates(node: Any) -> int:
    """In place: remove ``trigger`` when ``platform`` says the same thing.

    HA refuses a trigger carrying both keys (the live Apple TV proposal was
    exactly this), and models add both as synonyms since the docs mix them.
    Equal values means a pure duplicate; conflicting ones are left for HA's
    own validator to refuse with its precise message.
    """
    fixed = 0
    if isinstance(node, dict):
        if node.get("trigger") is not None and node.get("trigger") == node.get("platform"):
            del node["trigger"]
            fixed += 1
        for value in list(node.values()):
            fixed += _drop_trigger_duplicates(value)
    elif isinstance(node, list):
        for item in node:
            fixed += _drop_trigger_duplicates(item)
    return fixed


def _is_time_node(node: dict[str, Any]) -> bool:
    """A time trigger or time condition — the only place HA wants mon..sun."""
    return (
        node.get("platform") == "time"
        or node.get("trigger") == "time"
        or node.get("condition") == "time"
    )


def _normalise_weekdays(config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Convert ISO weekday integers (1=Mon..7=Sun) to HA's day-name strings.

    Scoped to ``weekday`` keys *inside a time trigger/condition* (a dict whose
    ``platform``/``trigger``/``condition`` is ``time``): that is the sole place
    HA wants ``mon``..``sun`` and where small models hand over integers.
    Converting ``weekday`` anywhere would also rewrite a legitimate service-call
    payload (``data: {weekday: 3}``) to ``"wed"`` and silently break it. Returns
    the (copied) config and whether anything was converted.
    """
    changed = False

    def conv(value: Any) -> Any:
        nonlocal changed
        if isinstance(value, list):
            return [conv(item) for item in value]
        name = weekday_name(value)
        if name is not None:
            changed = True
            return name
        return value

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            in_time = _is_time_node(node)
            return {
                key: (conv(value) if in_time and key == "weekday" else walk(value))
                for key, value in node.items()
            }
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(config), changed


def _walk(node: Any, path: str, visit: Any) -> None:  # noqa: ANN001
    """Depth-first walk of the config tree with dotted paths.

    ``visit`` receives (path, key, value, owner): the OWNER node so a check
    can tell where a key sits — the device_id of a ``platform: device``
    trigger is the trigger itself (what the UI writes), while a device_id in
    an action target is still the thing we refuse.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            visit(f"{path}.{key}", key, value, node)
            _walk(value, f"{path}.{key}", visit)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _walk(item, f"{path}[{index}]", visit)
    elif isinstance(node, str) and node.strip().startswith("{{"):
        visit(f"{path}", None, node, None)


def _is_device_trigger(owner: Any) -> bool:
    """True when a key sits directly inside a ``platform: device`` trigger."""
    return (
        isinstance(owner, dict) and (owner.get("platform", owner.get("trigger")) or "") == "device"
    )


def _template_entities(node: str) -> set[str]:
    """Every entity referenced inside a Jinja template string (states('x'),
    states["x"], state_attr('x', ...)). One extractor for the collector
    and the validator so the two can never disagree on what a template
    touches."""
    found: set[str] = set()
    for regex in (_STATE_IN_TEMPLATE_RE, _STATE_SUBSCRIPT_RE, _STATE_ATTR_RE):
        found.update(regex.findall(node))
    return found


def automation_entities(config: dict[str, Any]) -> set[str]:
    """Every entity id referenced anywhere in the config (values + templates)."""
    found: set[str] = set()

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "entity_id":
                    values = value if isinstance(value, list) else [value]
                    for entity in values:
                        if isinstance(entity, str) and is_valid_entity_id(entity.strip()):
                            found.add(entity.strip())
                visit(value)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, str):
            found.update(_template_entities(node))
        return

    visit(config)
    return found


def build_allowed_entities(
    observed: Iterable[str],
    *taught: Iterable[str],
    config: dict[str, Any] | None = None,
) -> set[str]:
    """The ONE whitelist every proposal/create gate is checked against.

    Observed household entities ∪ every taught source (the demonstration's
    captures, a record's demo entities, a pattern's steps and action
    targets) ∪ the entities ``config`` itself references (an anchor being
    edited or a live item being revised — an edit is legitimate precisely
    against what already exists).

    The gates differ only in WHICH taught sources they
    pass, never in the rule. If a gate appears to need a different rule,
    add a parameter here — do not fork this function.
    """
    allowed = set(observed)
    for source in taught:
        allowed |= set(source)
    if config is not None:
        allowed |= automation_entities(config)
    return allowed


def _action_calls_in(node: Any, found: set[tuple[str, str]] | None = None) -> set[tuple[str, str]]:
    """Every (service, entity) pair a script tree invokes, wherever nested.

    choose/sequence, parallel, repeat — a demonstrated action must be
    reproducible inside any of those shapes, so the scan is whole-tree.
    A service call without a literal target entity (a notification, say)
    yields no pair and is judged by the ordinary checks.
    """
    if found is None:
        found = set()
    if isinstance(node, dict):
        verb = node.get("action", node.get("service"))
        if (
            isinstance(verb, str)
            and _SERVICE_SHAPE_RE.match(verb)
            and verb.split(".", 1)[0] not in _NON_SERVICES
            and is_valid_entity_id(verb)
        ):
            target = node.get("target")
            entities = (
                target.get("entity_id") if isinstance(target, dict) else node.get("entity_id")
            )
            for entity in entities if isinstance(entities, list) else [entities]:
                if isinstance(entity, str) and is_valid_entity_id(entity.strip()):
                    found.add((verb, entity.strip()))
        for value in node.values():
            _action_calls_in(value, found)
    elif isinstance(node, list):
        for item in node:
            _action_calls_in(item, found)
    return found


def demo_equivalence_errors(
    config: dict[str, Any],
    *,
    trigger_entities: set[str],
    action_calls: set[tuple[str, str]],
    tolerated_services: frozenset[str] = frozenset({PLACEHOLDER_SERVICE}),
) -> list[str]:
    """Refuse a draft that drops from or adds to the demonstration.

    The demonstration IS the contract — the rule the panel teaches: the
    automation triggers on EXACTLY the recorded trigger entities and
    reproduces EVERY demonstrated service call, nothing invented. What a
    household wants beyond the recording is recorded (Propose again) or
    asked for afterwards (Refine, where the user's message outranks this).

    ``action_calls`` holds ``(service, entity)`` pairs as
    ``state_to_action`` derives them — the same suggested calls the prompt
    lists verbatim. The zero-action candidate's placeholder service is
    tolerated on the found side: it is PHIL9000's stand-in, not a defect
    of the draft.
    """
    errors: list[str] = []
    triggers = config.get("triggers", config.get("trigger"))
    found_triggers: set[str] = set()
    for index, trigger in enumerate(triggers if isinstance(triggers, list) else []):
        if not isinstance(trigger, dict):
            continue
        if trigger.get("platform", trigger.get("trigger")) != "state":
            errors.append(
                f"triggers[{index}]: every trigger comes from the demonstration — "
                "platform: state on a recorded entity"
            )
            continue
        entities = trigger.get("entity_id")
        for entity in entities if isinstance(entities, list) else [entities]:
            if isinstance(entity, str) and is_valid_entity_id(entity.strip()):
                found_triggers.add(entity.strip())
    for entity in sorted(trigger_entities - found_triggers):
        errors.append(
            f"{entity} was recorded as a trigger — the automation must trigger on it "
            "(platform: state on the entity)"
        )
    for entity in sorted(found_triggers - trigger_entities):
        errors.append(
            f"trigger on {entity} was never demonstrated as a trigger — do not add one; "
            "record it instead"
        )

    found_calls = {pair for pair in _action_calls_in(config) if pair[0] not in tolerated_services}
    want = {pair for pair in action_calls if pair[0] not in tolerated_services}
    for service, entity in sorted(want - found_calls):
        errors.append(
            f"the demonstrated action {service} on {entity} is missing — reproduce every "
            "action the demonstration performed"
        )
    for service, entity in sorted(found_calls - want):
        errors.append(
            f"action {service} on {entity} was never demonstrated — if it should happen, "
            "record doing it (Refine can change things after Create)"
        )
    return errors


def ha_service_exists(hass: Any) -> Any:  # Callable[[str, str], bool]
    """The one adapter for the service-exists seam.

    ``validate_native_automation`` takes the question "does HA offer this
    service" as a callable so tests run without a live HA; in production
    every site must answer it with ``hass.services.has_service``. That
    binding lives here — six call sites hand-rolled the same lambda and
    one used the bare method, exactly the copy-paste drift rule #7 warns
    about.
    """
    return hass.services.has_service


def validate_native_automation(
    config: dict[str, Any],
    *,
    allowed_entities: set[str],
    service_exists: Any,  # Callable[[str, str], bool]
) -> NativeValidation:
    """Validate an automation config against the demonstrated whitelist.

    ``allowed_entities`` is the observed/recorded entity set; every entity
    reference — including inside templates — must be in it. ``service_exists``
    answers whether HA offers a service (the integration wires it to
    ``hass.services``). Returns errors/refusals, warnings and the normalised
    config PHIL9000 will store.
    """
    report = NativeValidation()

    if not isinstance(config, dict):
        report.errors.append("the automation config is not a mapping")
        return report
    if len(str(config)) > _MAX_CHARS:
        report.errors.append(f"the automation config is too large (> {_MAX_CHARS} chars)")
        return report

    # Modern HA spelling is `triggers`/`actions`; the legacy singular forms
    # (`trigger`/`action` at the top level) are renamed by HA's schema —
    # accept either, count and cap whatever list landed.
    triggers = config.get("triggers", config.get("trigger"))
    actions = config.get("actions", config.get("action"))
    for required, found in (("triggers", triggers), ("actions", actions)):
        if found is None:
            report.errors.append(f"missing {required}")
    if report.errors:
        return report
    if not isinstance(triggers, list) or not isinstance(actions, list):
        report.errors.append("triggers and actions must be lists")
        return report

    if len(triggers) > _MAX_TRIGGERS:
        report.errors.append(f"too many triggers (> {_MAX_TRIGGERS})")
    if len(actions) > _MAX_ACTIONS:
        report.errors.append(f"too many actions (> {_MAX_ACTIONS})")
    if "use_blueprint" in config:
        report.errors.append("blueprints are not supported — write the triggers/actions directly")
    if report.errors:
        return report

    # Normalise: weekday integers → strings (HA refuses ints); id/alias/
    # description are PHIL9000's to set; mode defaults.
    config, weekday_fixed = _normalise_weekdays(config)
    if weekday_fixed:
        report.warnings.append(
            "weekday numbers were converted to day names (Home Assistant needs mon..sun)"
        )
        report.adjusted = True
    dupes = _drop_trigger_duplicates(config)
    if dupes:
        report.warnings.append(
            f"{dupes} trigger(s) carried both 'trigger' and 'platform' — Home "
            "Assistant accepts only one, the duplicates were removed"
        )
        report.adjusted = True
    normalized = {k: v for k, v in config.items() if k not in ("id", "alias", "description")}
    mode = config.get("mode")
    if len(triggers) > 1 and mode in (None, "single"):
        # Multi-trigger automations run queued: HA's 'single' default silently
        # drops a second trigger that arrives while the first run is busy
        # (rapid pause/play leaves the light in the wrong state). Small models
        # keep writing 'mode: single' despite the prompt rule, so normalise
        # both the missing and the explicit case; 'parallel'/'restart' stay
        # as written.
        normalized["mode"] = "queued"
        if mode == "single":
            report.warnings.append(
                "mode 'single' was changed to 'queued' — with several triggers, a "
                "second firing during a running action would otherwise be dropped"
            )
        report.adjusted = True
    elif mode is None:
        normalized["mode"] = "single"
        report.adjusted = True
    for key in ("id", "alias", "description"):
        if key in config:
            report.adjusted = True
    report.config = normalized

    _trigger_shape_errors(normalized, "", report.errors)
    _walk(
        normalized,
        "",
        lambda path, key, value, owner: _check_node(
            path, key, value, owner, allowed_entities, service_exists, report
        ),
    )
    return report


def _check_node(
    path: str,
    key: str | None,
    value: Any,
    owner: Any,
    allowed_entities: set[str],
    service_exists: Any,  # Callable[[str, str], bool]
    report: NativeValidation,
) -> None:
    """Validate one node: targeting keys, services, entity refs, templates."""
    if isinstance(key, str) and key in _TARGETING_KEYS:
        if key == "device_id" and _is_device_trigger(owner):
            # The device_id of a device trigger IS the trigger: the block the
            # UI writes and PHIL9000 copies verbatim from a demonstrated
            # press. Nothing runs on the device here — the integration wires
            # the trigger onto its press stream. Action targets keep the ban.
            return
        report.errors.append(f"{path}: targets {key} {value!r} — use explicit entity_id")
        return
    if isinstance(key, str) and key == "entity_id":
        values = list(value) if isinstance(value, list) else [value]
        for entity in values:
            if not isinstance(entity, str):
                continue
            entity = entity.strip()
            if not is_valid_entity_id(entity):
                # A template-valued target ("{{ trigger.entity_id }}", a
                # rendered input_text) names its entity only when Home
                # Assistant renders it, so it could never be checked here.
                # Refusing keeps the promise real: every target of a
                # PHIL9000-authored automation is a literal entity that
                # passed the demonstrated/observed whitelist.
                report.errors.append(
                    f"{path}: entity_id {entity!r} is not a literal entity id — "
                    "templates are refused because their target cannot be checked"
                )
            elif entity not in allowed_entities:
                report.errors.append(
                    f"{path}: {entity} was never demonstrated or observed — refusing it"
                )
        return
    if (
        isinstance(key, str)
        and key in _SERVICE_KEYS
        and isinstance(value, str)
        and _SERVICE_SHAPE_RE.match(value)
        and value.split(".", 1)[0] not in _NON_SERVICES
    ):
        if not is_valid_entity_id(value):
            # Any domain.service-shaped value is judged here — a mixed-case
            # hallucination like "Persistent_notification.Create" must not
            # slip through: HA's service names are lowercase, so a mixed-case
            # spelling can never exist and is refused outright.
            report.errors.append(f"{path}: service {value} is not a lower-case domain.service name")
            return
        domain, service = value.split(".", 1)
        if not service_exists(domain, service):
            report.errors.append(f"{path}: service {value} does not exist in Home Assistant")
        return
    if isinstance(value, str):
        if _BARE_TO_STATE_RE.search(value):
            report.errors.append(
                f"{path}: trigger.to_state is an object — compare "
                "trigger.to_state.state == '...' (a bare comparison is always false)"
            )
        for entity in _template_entities(value):
            if entity not in allowed_entities:
                report.errors.append(
                    f"{path}: template references {entity}, which was never "
                    "demonstrated or observed"
                )
