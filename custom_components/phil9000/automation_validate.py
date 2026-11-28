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
from dataclasses import dataclass, field
from typing import Any

_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

# Keys that would target anything other than the demonstrated entities.
_TARGETING_KEYS = ("device_id", "area_id", "floor_id", "label_id")

# Script-action keys carrying a `domain.service` value (HA accepts both the
# legacy `service` and the new `action` spellings).
_SERVICE_KEYS = ("service", "action")

# Script verbs that look dotted but are not services.
_NON_SERVICES = ("delay", "wait_template", "wait_for_trigger", "repeat", "stop")

_MAX_CHARS = 10000
_MAX_TRIGGERS = 50
_MAX_ACTIONS = 100
_STATE_IN_TEMPLATE_RE = re.compile(r"states?\(\s*'([a-z0-9_]+\.[a-z0-9_]+)'\s*\)")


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


def _walk(node: Any, path: str, visit: Any) -> None:  # noqa: ANN001
    """Depth-first walk of the config tree with dotted paths."""
    if isinstance(node, dict):
        for key, value in node.items():
            visit(f"{path}.{key}", key, value)
            _walk(value, f"{path}.{key}", visit)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _walk(item, f"{path}[{index}]", visit)
    elif isinstance(node, str) and node.strip().startswith("{{"):
        visit(f"{path}", None, node)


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

    # Normalise: id/alias/description are PHIL9000's to set; mode defaults.
    normalized = {k: v for k, v in config.items() if k not in ("id", "alias", "description")}
    if config.get("mode") != "single" and "mode" not in normalized:
        normalized["mode"] = "single"
        report.adjusted = True
    for key in ("id", "alias", "description"):
        if key in config:
            report.adjusted = True
    report.config = normalized

    _walk(
        normalized,
        "",
        lambda path, key, value: _check_node(
            path, key, value, allowed_entities, service_exists, report
        ),
    )
    return report


def _check_node(
    path: str,
    key: str | None,
    value: Any,
    allowed_entities: set[str],
    service_exists: Any,  # Callable[[str, str], bool]
    report: NativeValidation,
) -> None:
    """Validate one node: targeting keys, services, entity refs, templates."""
    _ = path
    if isinstance(key, str) and key in _TARGETING_KEYS:
        report.errors.append(f"{path}: targets {key} {value!r} — use explicit entity_id")
        return
    if isinstance(key, str) and key == "entity_id":
        values = list(value) if isinstance(value, list) and not isinstance(value, str) else [value]
        for entity in values:
            if not isinstance(entity, str):
                continue
            entity = entity.strip()
            if _ENTITY_ID_RE.match(entity) and entity not in allowed_entities:
                report.errors.append(
                    f"{path}: {entity} was never demonstrated or observed — refusing it"
                )
        return
    if (
        isinstance(key, str)
        and key in _SERVICE_KEYS
        and isinstance(value, str)
        and _ENTITY_ID_RE.match(value)
        and value.split(".", 1)[0] not in _NON_SERVICES
    ):
        domain, service = value.split(".", 1)
        if not service_exists(domain, service):
            report.errors.append(f"{path}: service {value} does not exist in Home Assistant")
        return
    if isinstance(value, str):
        for entity in _STATE_IN_TEMPLATE_RE.findall(value):
            if entity not in allowed_entities:
                report.errors.append(
                    f"{path}: template references {entity}, which was never "
                    "demonstrated or observed"
                )
