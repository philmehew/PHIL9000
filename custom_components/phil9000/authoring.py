"""Authoring a proposal's automation draft: the origin-agnostic mode switch.

Pure Python — no Home Assistant imports (guarded by tests/test_purity.py).

The one-proposal-pipeline plan (decision E3) makes *authoring* switchable and
identical for both origins: when an LLM is configured it writes the automation
YAML, otherwise a deterministic build runs, and an LLM whose output is rejected
falls back to the deterministic build **loudly**. This module holds the pure
parts — the mode decision and the prompt that turns a learned pattern into a
YAML-authoring request. The async orchestration (agent call, whitelist
validation, repair retry, loud fallback, persist) lives in ``analysis.py``
(on the ``agent`` transport), mirroring the recorded proposal pass so both
origins author the same way.
"""

from __future__ import annotations

from typing import Any

from .const import WEEKDAY_NAMES
from .models import Behaviour
from .prompts import LLM_YAML_OUTPUT_RULE
from .yaml_store import dump_yaml_string

# ``authored_by`` values carried on a draft (see ``Behaviour.draft_authored_by``).
AUTHORED_LLM = "llm"
AUTHORED_DETERMINISTIC = "deterministic"
# An LLM pass was asked for and rejected (not YAML / refused after repair);
# the deterministic build produced the draft instead. Surfaced on the card and
# in the Analysis log — the fallback is never silent.
AUTHORED_FALLBACK = "deterministic (fallback)"

MODES = (AUTHORED_LLM, AUTHORED_DETERMINISTIC)


def decide_authoring_mode(llm_available: bool, requested: str | None) -> str:
    """Which authoring mode a proposal runs in.

    The switch the user asked for: with no LLM configured everything is
    deterministic (the only option); with an LLM configured the default is the
    LLM, and the caller may explicitly request the deterministic build instead
    (a "Build from what I have" button). An explicit ``"llm"`` request is
    honoured only when one is genuinely available — there is nothing to call
    otherwise, so it degrades to the deterministic build.
    """
    if requested == AUTHORED_DETERMINISTIC:
        return AUTHORED_DETERMINISTIC
    # "llm" (explicit or unset) means the same thing: LLM when one is
    # genuinely available, deterministic otherwise.
    return AUTHORED_LLM if llm_available else AUTHORED_DETERMINISTIC


_PATTERN_YAML_TEMPLATE = """You are a smart-home automation designer. PHIL9000 discovered \
this recurring pattern in the household's history. Write the Home Assistant automation that \
captures it.

Entity whitelist — use ONLY these exact entity ids in triggers, conditions and actions:
{allowed}

The discovered pattern — a sequence of state changes, the last of which is the moment to act:
{steps}

Schedule: {schedule}

Suggested actions to perform when it happens:
{actions}

The user's own notes about what this should mean (these outrank your guesses):
{notes}

How to shape it:
- The trigger block below is compiled evidence — copy it into `triggers:` VERBATIM, \
complete, unchanged. State-change steps compile to `platform: state`; button presses \
compile to `platform: device` (the pipe a legacy button's presses travel on — it has \
no entity). Never invent, rename, drop or add a trigger:

{triggers_yaml}

- Each EARLIER step becomes a `condition: template` asserting that entity is still in its \
expected state and changed within the step's gap of the next one, so the sequence must have \
just happened — do not turn earlier steps into separate triggers.
- The schedule becomes a `condition: time` with `after`/`before` and `weekday` (mon..sun); \
omit it when the pattern has no schedule.
- The suggested actions are what the household actually did: EVERY one must appear in \
`actions:` exactly as listed (service, target, data) — not nested inside a `choose`, not \
altered. The pattern is the contract: what the user wants beyond it comes later, via Refine.
- `mode: single` unless a multi-trigger design genuinely needs `queued`.

Reply with ONLY the automation YAML — no fences needed, no prose, no code comments.
"""


def build_pattern_yaml_prompt(
    behaviour: Behaviour,
    *,
    allowed_entities: set[str],
    triggers: list[dict[str, Any]],
) -> str:
    """The prompt that asks the model to write YAML for a learned pattern.

    Grounded in the same whitelist and validator as the recorded flow, so the
    model's freedom is bounded by entities the household actually has. Since
    v0.20.0 the TRIGGERS are no longer the model's to write: the caller passes
    the deterministic compile's trigger block (device-trigger press configs
    included) and the prompt commands it copied verbatim — the containment
    gate refuses a draft that does not. The step ordering and gaps stay
    spelled out because the temporal CONDITIONS are the model's job, bounded
    by the validator — the difference from the pure deterministic build.
    """
    step_lines = []
    for index, step in enumerate(behaviour.steps):
        role = " (act here)" if index == len(behaviour.steps) - 1 else ""
        gap = "" if index == 0 else f", within {step.max_gap_seconds}s of the previous"
        step_lines.append(f"- {step.entity_id} → {step.to_state}{gap}{role}")
    if behaviour.weekdays:
        days = "weekdays " + ",".join(
            name for index, name in enumerate(WEEKDAY_NAMES, start=1) if index in behaviour.weekdays
        )
    else:
        days = "any day"
    if behaviour.time_start and behaviour.time_end:
        days += f", between {behaviour.time_start:%H:%M} and {behaviour.time_end:%H:%M} UTC"
    elif behaviour.time_start:
        days += f", after {behaviour.time_start:%H:%M} UTC"
    elif behaviour.time_end:
        days += f", before {behaviour.time_end:%H:%M} UTC"
    if behaviour.actions:
        action_lines = [
            f"- {a.domain}.{a.service}"
            + (f" on {a.entity_id}" if a.entity_id else "")
            + (f" data={dict(a.data)}" if a.data else "")
            for a in behaviour.actions
        ]
        actions = "\n".join(action_lines)
    else:
        actions = (
            "(none observed — add one harmless action such as a "
            "persistent_notification.create announcing the pattern)"
        )
    return LLM_YAML_OUTPUT_RULE + _PATTERN_YAML_TEMPLATE.format(
        allowed="\n".join(f"- {entity}" for entity in sorted(allowed_entities)) or "(none)",
        steps="\n".join(step_lines) or "(no steps)",
        triggers_yaml=dump_yaml_string({"triggers": triggers}),
        schedule=days,
        actions=actions,
        notes=behaviour.notes.strip() or "(none)",
    )
