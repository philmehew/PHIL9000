"""Tests for the pure authoring seam — the mode switch and the pattern prompt."""

from __future__ import annotations

from datetime import time

from custom_components.phil9000.authoring import (
    AUTHORED_DETERMINISTIC,
    AUTHORED_LLM,
    build_pattern_yaml_prompt,
    decide_authoring_mode,
)
from custom_components.phil9000.models import Behaviour, BehaviourAction, BehaviourStep
from custom_components.phil9000.pattern_native import compile_behaviour
from custom_components.phil9000.prompts import LLM_YAML_OUTPUT_RULE

OFFICE = "binary_sensor.office_presence"
KITCHEN = "binary_sensor.kitchen_presence"


# -- the switch the user asked for ------------------------------------------


def test_no_llm_is_always_deterministic() -> None:
    assert decide_authoring_mode(False, None) == AUTHORED_DETERMINISTIC
    # even an explicit request for the model cannot summon one that isn't there
    assert decide_authoring_mode(False, AUTHORED_LLM) == AUTHORED_DETERMINISTIC


def test_llm_is_the_default_but_overridable() -> None:
    assert decide_authoring_mode(True, None) == AUTHORED_LLM
    assert decide_authoring_mode(True, AUTHORED_LLM) == AUTHORED_LLM
    # "Build from what I have" is honoured when a model is available
    assert decide_authoring_mode(True, AUTHORED_DETERMINISTIC) == AUTHORED_DETERMINISTIC


# -- the prompt is grounded in the pattern and the whitelist ----------------


def _pattern(*, actions: list[BehaviourAction]) -> Behaviour:
    return Behaviour(
        id="p1",
        name="End of work day",
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=240),
        ],
        weekdays={1, 2, 3, 4, 5},
        time_start=time(17),
        time_end=time(18),
        actions=actions,
    )


def test_prompt_states_steps_schedule_and_whitelist() -> None:
    pattern = _pattern(
        actions=[BehaviourAction(domain="switch", service="turn_off", entity_id="switch.desk")]
    )
    prompt = build_pattern_yaml_prompt(
        pattern,
        allowed_entities={OFFICE, KITCHEN},
        triggers=list(compile_behaviour(pattern).config["triggers"]),
    )

    # the output contract is the same rule every native YAML prompt uses
    assert prompt.startswith(LLM_YAML_OUTPUT_RULE)
    assert OFFICE in prompt and KITCHEN in prompt
    # the last step is marked as the trigger moment
    assert "(act here)" in prompt
    # the earlier step's gap is spelled out for the model to encode
    assert "within 240s" in prompt
    # the schedule is rendered for a time condition
    assert "weekdays mon,tue,wed,thu,fri" in prompt
    assert "17:00" in prompt and "18:00" in prompt
    # a demonstrated action is handed over verbatim
    assert "switch.turn_off" in prompt
    # v0.20.0: the trigger is the compile's, quoted verbatim for copying —
    # the model no longer shapes triggers (device presses included).
    assert "VERBATIM" in prompt
    assert "platform: state" in prompt
    assert f"entity_id: {KITCHEN}" in prompt


def test_prompt_without_actions_invites_a_harmless_one() -> None:
    prompt = build_pattern_yaml_prompt(
        _pattern(actions=[]),
        allowed_entities={OFFICE, KITCHEN},
        triggers=list(compile_behaviour(_pattern(actions=[])).config["triggers"]),
    )
    assert "persistent_notification.create" in prompt


def test_prompt_carries_the_users_notes() -> None:
    """Notes typed before Propose reach the model as its top-priority brief."""
    pattern = _pattern(actions=[])
    pattern.notes = "only when the house is already dark"
    prompt = build_pattern_yaml_prompt(
        pattern,
        allowed_entities={OFFICE, KITCHEN},
        triggers=list(compile_behaviour(pattern).config["triggers"]),
    )
    assert "only when the house is already dark" in prompt
    # a pattern with no notes says so rather than leaving the slot blank
    bare = build_pattern_yaml_prompt(
        _pattern(actions=[]),
        allowed_entities={OFFICE},
        triggers=list(compile_behaviour(_pattern(actions=[])).config["triggers"]),
    )
    assert "outrank your guesses" in bare
