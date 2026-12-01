"""Pure tests for the analyser: summarise, prompt, and proposal validation.

These run without Home Assistant. The guardrails matter most here: the LLM
can only ever produce inert, schema-valid CANDIDATE behaviours.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta

from custom_components.phil9000.analyser import (
    LLM_JSON_OUTPUT_RULE,
    MAX_PROPOSALS_PER_RUN,
    PROPOSAL_PREFIX,
    behaviour_signature,
    build_prompt,
    covered_by_automation,
    parse_analysis_reply,
    summarise_history,
)
from custom_components.phil9000.models import Behaviour, BehaviourStatus, BehaviourStep
from tests.helpers import end_of_work_day

OFFICE = "binary_sensor.office_presence"
KITCHEN = "binary_sensor.kitchen_presence"


def parse_new(text: str, existing: list[Behaviour] | None = None) -> list[Behaviour]:
    """New proposals from a raw (possibly legacy-array) reply.

    The old parse_new() API is gone; these tests exercise the same
    extraction/validation/dedupe pipeline through the refinement parser.
    """
    return parse_analysis_reply(text, existing or []).new


def _events(day_offsets=3):
    """Evening handoff at 17:30/17:32 UTC on consecutive days."""
    events = {OFFICE: [], KITCHEN: []}
    for offset in range(day_offsets):
        day = datetime(2026, 11, 20 + offset, tzinfo=UTC)
        events[OFFICE].append((day.replace(hour=8), "on"))
        events[OFFICE].append((day.replace(hour=17, minute=30), "off"))
        events[KITCHEN].append((day.replace(hour=17, minute=32), "on"))
    return events


# -- summarise ----------------------------------------------------------------


def test_summarise_lists_entities_days_and_states():
    summary = summarise_history(_events())
    lines = summary.splitlines()
    assert len(lines) == 2  # one line per entity, sorted
    assert lines[0].startswith(KITCHEN)
    assert "off@17:30" in summary and "on@17:32" in summary
    assert "Fri 2026-11-20" in summary


def test_summarise_orders_days_chronologically_not_alphabetically():
    """Review #5 F3: day keys were "Fri 2026-11-27" — sorted() ordered the
    week by weekday name (Fri < Mon < Sat < Sun < Thu < Tue < Wed), so a
    window crossing a weekend scrambled the digest the prompt promised was
    in order. Keys are now ISO dates, with "%a" as display only."""
    events = {
        OFFICE: [
            (datetime(2026, 11, 27, hour=8, tzinfo=UTC), "on"),  # Fri
            (datetime(2026, 11, 28, hour=8, tzinfo=UTC), "off"),  # Sat
            (datetime(2026, 11, 30, hour=8, tzinfo=UTC), "on"),  # Mon
        ]
    }
    line = summarise_history(events)
    assert line.index("Fri 2026-11-27") < line.index("Sat 2026-11-28")
    assert line.index("Sat 2026-11-28") < line.index("Mon 2026-11-30")

    # The day-compressed constant-state path (refresh-spam markers) sorts
    # by the same ISO keys — a week of markers renders in order too.
    marker = {
        "binary_sensor.marker": [
            (datetime(y, m, d, hour=23, tzinfo=UTC), "nightly")
            for (y, m, d) in [(2026, 11, 27), (2026, 11, 28), (2026, 11, 30)]
        ]
    }
    compressed = summarise_history(marker)
    assert compressed.index("Fri 2026-11-27") < compressed.index("Sat 2026-11-28")
    assert compressed.index("Sat 2026-11-28") < compressed.index("Mon 2026-11-30")


def test_summarise_caps_long_histories():
    events = {"sensor.x": [(datetime(2026, 1, 1, tzinfo=UTC), str(i)) for i in range(300)]}
    summary = summarise_history(events)
    assert "(+240 earlier events)" in summary  # cap is 60, most recent kept


def test_summarise_shrinks_to_fit_the_char_budget():
    # A pathological window (many entities, all flapping) must not produce a
    # prompt the LLM will choke on: the per-entity cap halves until the
    # digest fits SUMMARY_CHAR_BUDGET.
    from custom_components.phil9000.analyser import SUMMARY_CHAR_BUDGET

    events = {
        f"sensor.s{i}": [
            (datetime(2026, 11, 1, tzinfo=UTC) + timedelta(hours=h), str(h % 2)) for h in range(200)
        ]
        for i in range(50)
    }
    summary = summarise_history(events)
    assert len(summary) <= SUMMARY_CHAR_BUDGET
    assert "(+earlier" not in summary  # truncation notes say how much was cut
    assert "(+" in summary


def test_summarise_drops_constant_state_spam_but_keeps_rare_markers():
    # A constant state repeated past the cap is refresh spam (a real week
    # had one entity reporting 'off' 5,700 times) — but the same state a
    # handful of times at distinct moments is a rhythm marker and stays.
    spam = {
        "light.spam": [(datetime(2026, 11, 2, hour=h % 24, tzinfo=UTC), "off") for h in range(80)],
    }
    assert "light.spam" not in summarise_history(spam)

    marker = {
        "binary_sensor.kitchen": [
            (datetime(2026, 11, 20 + d, hour=17, minute=32, tzinfo=UTC), "on") for d in range(3)
        ],
    }
    summary = summarise_history(marker)
    assert "binary_sensor.kitchen" in summary
    assert "on@17:32" in summary


def test_reply_schema_matches_the_parser_contract():
    # The schema documents the reply contract: "updates" items carry an id,
    # "new" items don't, steps need entity_id and to_state, and the whole
    # reply needs both lists. The parser enforces this; the schema is kept
    # probatio-compatible so HA's ai_task structured output can take it
    # once Home Assistant's merged LLM serializer handles the UNSUPPORTED
    # sentinel correctly.
    from custom_components.phil9000.analyser import ANALYSIS_REPLY_SCHEMA

    assert ANALYSIS_REPLY_SCHEMA["required"] == ["updates", "new"]
    props = ANALYSIS_REPLY_SCHEMA["properties"]
    assert set(props) == {"updates", "new"}
    update_item = props["updates"]["items"]
    new_item = props["new"]["items"]
    assert "id" in update_item["required"] and "id" not in new_item["required"]
    for item in (update_item, new_item):
        assert item["required"] == [
            *[k for k in ("id",) if k in item["required"]],
            "name",
            "description",
            "steps",
        ]
        step = item["properties"]["steps"]["items"]
        assert step["required"] == ["entity_id", "to_state"]
        gap = step["properties"]["max_gap_seconds"]
        assert gap["minimum"] == 5 and gap["maximum"] == 86400
    # Steps need at least 2 entries — the same rule the parser enforces.
    assert new_item["properties"]["steps"]["minItems"] == 2
    # Weekday bounds mirror the parser's 1..7 ISO days.
    days = new_item["properties"]["weekdays"]["items"]
    assert days["minimum"] == 1 and days["maximum"] == 7


# -- prompt --------------------------------------------------------------------


def test_prompt_includes_summary_and_behaviours_with_ids():
    prompt = build_prompt("OFFICE TEXT", [end_of_work_day()])
    assert "OFFICE TEXT" in prompt
    assert "End of work day" in prompt
    assert "confirmed" in prompt
    assert "end_of_work_day" in prompt  # ids so the LLM can reference candidates
    assert "ONLY a JSON object" in prompt
    assert "NEVER put a confirmed" in prompt
    empty = build_prompt("S", [])
    assert "Current behaviours (JSON" in empty


def test_prompt_opens_with_the_json_output_rule():
    """Same rule as the recording prompts: HA's ai_task persona makes small
    models analyze in prose unless the user message overrides it."""
    from custom_components.phil9000.analyser import LLM_JSON_OUTPUT_RULE

    assert build_prompt("OFFICE TEXT", [end_of_work_day()]).startswith(LLM_JSON_OUTPUT_RULE)
    # custom templates get the rule too — it is orthogonal to the wording
    assert build_prompt("s", [], template="CUSTOM {summary}").startswith(LLM_JSON_OUTPUT_RULE)


# -- proposal parsing ------------------------------------------------------------


def _proposal_json(**overrides) -> str:
    proposal = {
        "name": "Evening handoff",
        "description": "Office off then kitchen on.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "off"},
            {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 240},
        ],
        "weekdays": [1, 2, 3, 4, 5],
        "time_start": "17:00",
        "time_end": "19:00",
    }
    proposal.update(overrides)
    return json.dumps([proposal])


def test_valid_proposals_become_inert_candidates():
    proposals = parse_new(_proposal_json())
    assert len(proposals) == 1
    behaviour = proposals[0]
    assert behaviour.status is BehaviourStatus.CANDIDATE
    assert behaviour.actions == []  # LLM never attaches actions
    assert behaviour.occurrences == 0
    assert behaviour.id.startswith(PROPOSAL_PREFIX)
    assert behaviour.steps[1].max_gap_seconds == 240
    assert behaviour.weekdays == {1, 2, 3, 4, 5}
    assert behaviour.time_start.hour == 17


def test_proposals_survive_markdown_fencing_and_prose():
    fenced = f"Here you go:\n```json\n{_proposal_json()}\n```\nHope that helps!"
    assert len(parse_new(fenced)) == 1
    prose = f"I found this pattern: {_proposal_json()} end of report."
    assert len(parse_new(prose)) == 1


def test_wrapped_object_and_empty_replies():
    wrapped = json.dumps({"behaviours": json.loads(_proposal_json())})
    assert len(parse_new(wrapped)) == 1
    assert parse_new("Sorry, no patterns found.") == []
    assert parse_new("") == []
    assert parse_new("[oops") == []


def test_malformed_proposals_are_dropped_individually():
    reply = json.dumps(
        [
            {"name": "One step only", "steps": [{"entity_id": OFFICE, "to_state": "off"}]},
            {
                "name": "No entity",
                "steps": [
                    {"entity_id": "office", "to_state": "off"},
                    {"entity_id": KITCHEN, "to_state": "on"},
                ],
            },
            {"name": "Not a dict"},
            json.loads(_proposal_json())[0],
        ]
    )
    proposals = parse_new(reply)
    assert [b.name for b in proposals] == ["Evening handoff"]


def test_actions_from_llm_are_ignored_and_bad_fields_defaulted():
    reply = json.dumps(
        [
            {
                "name": "Tempting automation",
                "steps": [
                    {"entity_id": OFFICE, "to_state": "off"},
                    {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": "huge"},
                ],
                "weekdays": [1, 9, "x", None],
                "time_start": "17:00",  # no time_end -> window dropped entirely
                "actions": [{"domain": "switch", "service": "turn_off"}],
            }
        ]
    )
    behaviour = parse_new(reply)[0]
    assert behaviour.actions == []
    assert behaviour.steps[1].max_gap_seconds == 300  # invalid gap -> default
    assert behaviour.weekdays == {1}
    assert behaviour.time_start is None and behaviour.time_end is None


def test_duplicates_of_existing_behaviours_are_skipped():
    existing = end_of_work_day()
    same = json.dumps(
        [
            {
                "name": "Slightly different name",
                "steps": [
                    {"entity_id": OFFICE, "to_state": "off"},
                    {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 300},
                ],
                "weekdays": [1, 2, 3, 4, 5],
                "time_start": "16:00",
                "time_end": "19:00",
            }
        ]
    )
    assert parse_new(same, [existing]) == []


def test_ids_are_deterministic_and_reruns_are_idempotent():
    first = parse_new(_proposal_json())
    again = parse_new(_proposal_json(), first)
    second_run = parse_new(_proposal_json())
    assert again == []
    assert first[0].id == second_run[0].id


# -- guardrail drops are reported --------------------------------------------------


def test_dismissed_restatement_is_dropped_with_reason():
    # Real-world: the model "restates" a dismissed pattern with shifted
    # weekdays/times, which sneaks past the exact-signature check. The step
    # sequence alone says it is the same rejected pattern.
    from tests.helpers import end_of_work_day as seed

    dismissed = seed(status=BehaviourStatus.DISMISSED)
    dismissed.name = "Morning wake-up routine"
    restatement = json.dumps(
        {
            "updates": [],
            "new": [
                {
                    "name": "Morning wake-up sequence",
                    "description": "same old thing",
                    "steps": [
                        {"entity_id": OFFICE, "to_state": "off"},
                        {"entity_id": KITCHEN, "to_state": "on"},
                    ],
                    "weekdays": [2, 3, 4],  # trivially different
                    "time_start": "16:00",
                    "time_end": "19:00",
                }
            ],
        }
    )
    result = parse_analysis_reply(restatement, [dismissed])
    assert result.new == []
    assert result.dropped == [
        ("Morning wake-up sequence", "restates the dismissed 'Morning wake-up routine'")
    ]


def test_guardrail_drop_reasons_are_reported():
    reply = json.dumps(
        {
            "updates": [],
            "new": [
                {
                    "name": "Solo",
                    "description": "one step is not a pattern",
                    "steps": [{"entity_id": "light.stairs", "to_state": "on"}],
                },
                {
                    "name": "Bogus",
                    "description": "no steps at all",
                    "steps": [],
                },
                {
                    "name": "Broken",
                    "description": "bad field types",
                    "steps": [{"entity_id": "not a step", "to_state": 42}, {"to_state": "on"}],
                },
                {
                    "name": "Fine",
                    "description": "a real proposal",
                    "steps": [
                        {"entity_id": OFFICE, "to_state": "off"},
                        {"entity_id": KITCHEN, "to_state": "on"},
                    ],
                },
            ],
        }
    )
    result = parse_analysis_reply(reply, [])
    assert [b.name for b in result.new] == ["Fine"]
    assert ("Solo", "needs 2 or more steps in a stable order") in result.dropped
    assert ("Bogus", "needs 2 or more steps in a stable order") in result.dropped
    assert ("Broken", "did not validate (bad entity ids, states or fields)") in result.dropped


def test_proposal_cap_is_enforced():
    reply = json.dumps(
        [
            {
                "name": f"Pattern {i}",
                "steps": [
                    {"entity_id": f"sensor.a{i}", "to_state": "on"},
                    {"entity_id": f"sensor.b{i}", "to_state": "off"},
                ],
            }
            for i in range(MAX_PROPOSALS_PER_RUN + 3)
        ]
    )
    assert len(parse_new(reply)) == MAX_PROPOSALS_PER_RUN


def test_signature_is_stable_and_action_free():
    proposals = parse_new(_proposal_json())
    assert behaviour_signature(proposals[0]) == behaviour_signature(parse_new(_proposal_json())[0])


# -- refinement protocol -------------------------------------------------------


def _candidate() -> Behaviour:
    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    behaviour.occurrences = 3
    behaviour.actions = []
    return behaviour


def _update_reply(candidate_id: str, **overrides) -> str:
    update = {
        "id": candidate_id,
        "name": "Work's done",
        "description": "Refined: consistently 17:30, gaps under 3 minutes.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "off"},
            {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 180},
        ],
        "weekdays": [1, 2, 3, 4, 5],
        "time_start": "17:00",
        "time_end": "18:30",
    }
    update.update(overrides)
    return json.dumps({"updates": [update], "new": []})


def test_refinement_updates_candidate_definition():
    candidate = _candidate()
    result = parse_analysis_reply(_update_reply(candidate.id), [candidate])

    assert result.refined == [candidate]  # the engine's own object, in place
    assert candidate.steps[1].max_gap_seconds == 180
    assert candidate.time_start == time(17, 0)
    assert candidate.time_end == time(18, 30)
    assert candidate.name == "Work's done"
    assert "Refined" in candidate.description
    # User-owned fields survive untouched.
    assert candidate.status is BehaviourStatus.CANDIDATE
    assert candidate.occurrences == 3


def test_confirmed_and_dismissed_are_hard_fixed():
    confirmed = end_of_work_day()
    dismissed = end_of_work_day(status=BehaviourStatus.DISMISSED)
    dismissed.id = "dismissed_one"

    reply = json.dumps(
        {
            "updates": [
                json.loads(_update_reply(confirmed.id))["updates"][0],
                json.loads(_update_reply(dismissed.id))["updates"][0],
            ],
            "new": [],
        }
    )
    result = parse_analysis_reply(reply, [confirmed, dismissed])

    assert result.refined == []
    assert confirmed.steps[1].max_gap_seconds == 300
    assert confirmed.name == "End of work day"
    assert dismissed.steps[1].max_gap_seconds == 300


def test_update_with_unknown_id_is_dropped():
    result = parse_analysis_reply(_update_reply("nope"), [_candidate()])
    assert result.refined == []


def test_update_collision_with_other_behaviour_is_dropped():
    candidate = _candidate()
    other = Behaviour(
        id="other",
        name="Other",
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=180),
        ],
        weekdays={1, 2, 3, 4, 5},
        time_start=time(17, 0),
        time_end=time(18, 30),
    )
    result = parse_analysis_reply(_update_reply(candidate.id), [candidate, other])
    assert result.refined == []
    assert candidate.steps[1].max_gap_seconds == 300  # left alone


def test_user_named_candidate_keeps_its_name_through_refinement():
    candidate = _candidate()
    candidate.name = "Dad clocks off"
    candidate.custom_name = True
    parse_analysis_reply(_update_reply(candidate.id), [candidate])
    assert candidate.name == "Dad clocks off"
    assert candidate.steps[1].max_gap_seconds == 180  # definition still refined


def test_mixed_reply_refines_and_adds():
    candidate = _candidate()
    new_pattern = {
        "name": "Morning coffee",
        "steps": [
            {"entity_id": "switch.coffee_machine", "to_state": "on"},
            {"entity_id": "binary_sensor.kitchen_presence", "to_state": "on"},
        ],
    }
    reply = json.dumps(
        {
            "updates": [json.loads(_update_reply(candidate.id))["updates"][0]],
            "new": [new_pattern],
        }
    )
    result = parse_analysis_reply(reply, [candidate])
    assert result.refined == [candidate]
    assert [b.name for b in result.new] == ["Morning coffee"]
    assert result.new[0].status is BehaviourStatus.CANDIDATE
    # Nightly proposals order newest-first in the panel, like recorded ones.
    assert result.new[0].created_at


def test_legacy_plain_array_reply_is_treated_as_new_only():
    candidate = _candidate()
    result = parse_analysis_reply(_proposal_json(), [candidate])
    assert result.refined == []
    assert [b.name for b in result.new] == ["Evening handoff"]


def test_refined_new_proposals_still_dedupe_across_runs():
    result = parse_analysis_reply(json.dumps({"new": json.loads(_proposal_json())}), [])
    assert len(result.new) == 1
    again = parse_analysis_reply(json.dumps({"new": json.loads(_proposal_json())}), result.new)
    assert again.new == []


def test_unparseable_and_empty_replies_yield_nothing():
    for babble in ["", "no json here", "[oops", json.dumps({"updates": "nope"})]:
        result = parse_analysis_reply(babble, [_candidate()])
        assert result.refined == []
        assert result.new == []


def test_custom_prompt_template_is_used():
    template = "HISTORY: {summary}\nKNOWN: {known}\ncap={cap}."
    prompt = build_prompt("office off", [], template)
    # the JSON output rule is prefixed on top of whatever template is used
    expected = f"HISTORY: office off\nKNOWN: []\ncap={MAX_PROPOSALS_PER_RUN}."
    assert prompt == LLM_JSON_OUTPUT_RULE + expected


def test_blank_template_falls_back_to_builtin():
    assert build_prompt("s", [], None) == build_prompt("s", [])
    assert build_prompt("s", [], "") == build_prompt("s", [])


# -- event entities in the digest ---------------------------------------------


def test_press_repeats_are_not_compressed_as_refresh_spam():
    from custom_components.phil9000.analyser import summarise_history

    # Same event type all week: for a state sensor this is refresh spam and
    # gets squashed; for a button it is five deliberate presses a day.
    button = "event.bedside_button"
    events = {
        button: [(datetime(2026, 11, day, 22, 0), "toggle") for day in range(16, 23)],
    }
    summary = summarise_history(events)
    assert summary.count("toggle@22:00") == 7


def test_chatty_button_survives_the_constant_drop():
    from custom_components.phil9000.analyser import MAX_EVENTS_PER_ENTITY, summarise_history

    events = {
        "event.play_room_remote": [
            (datetime(2026, 11, 22) + timedelta(minutes=index), "volume_up")
            for index in range(MAX_EVENTS_PER_ENTITY + 5)
        ]
    }
    summary = summarise_history(events)
    assert "event.play_room_remote" in summary
    assert "volume_up@" in summary


def test_prompt_explains_event_entities():
    from custom_components.phil9000.analyser import PROMPT_TEMPLATE

    assert "event.*" in PROMPT_TEMPLATE
    assert "pressed" in PROMPT_TEMPLATE


# -- observed-entity guardrail (Phase 3 parity with the Recorded whitelist) ----


def _new_reply(steps: list[dict], name: str = "Evening handoff") -> str:
    return json.dumps(
        {
            "updates": [],
            "new": [{"name": name, "description": "handoff", "steps": steps}],
        }
    )


_TWO_STEPS = [
    {"entity_id": OFFICE, "to_state": "off"},
    {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 120},
]


def test_unobserved_entity_drops_new_proposal():
    reply = _new_reply(
        [{"entity_id": OFFICE, "to_state": "off"}, {"entity_id": "light.hallway", "to_state": "on"}]
    )
    result = parse_analysis_reply(reply, [], allowed_entities={OFFICE, KITCHEN})

    assert result.new == []
    assert result.dropped == [
        ("Evening handoff", "uses light.hallway, which is not observed nor in the history")
    ]


def test_observed_steps_pass_the_guardrail():
    result = parse_analysis_reply(_new_reply(_TWO_STEPS), [], allowed_entities={OFFICE, KITCHEN})
    assert len(result.new) == 1
    assert result.new[0].steps[1].entity_id == KITCHEN


def test_guardrail_disabled_without_an_allowed_set():
    # Legacy callers (and unit-level parser tests) keep working unchanged.
    result = parse_analysis_reply(_new_reply(_TWO_STEPS), [])
    assert len(result.new) == 1


def test_update_introducing_unobserved_entity_is_refused():
    candidate = _candidate()
    reply = _update_reply(candidate.id)
    payload = json.loads(reply)
    payload["updates"][0]["steps"][1]["entity_id"] = "light.hallway"
    result = parse_analysis_reply(
        json.dumps(payload), [candidate], allowed_entities={OFFICE, KITCHEN}
    )

    assert result.refined == []
    assert candidate.steps[1].entity_id == KITCHEN  # left alone
    assert result.dropped and "update refused" in result.dropped[0][1]


def test_created_learned_pattern_is_not_reproposed():
    # A row rebuilt from a created native automation (demo pattern, status
    # CONFIRMED): the nightly must neither update it nor re-propose it.
    created = end_of_work_day(status=BehaviourStatus.CONFIRMED)
    created.id = "llm-abc12345"
    reply = json.dumps(
        {
            "updates": [],
            "new": [
                {
                    "name": "Evening handoff redux",
                    "description": "same pattern, invented name",
                    "steps": _TWO_STEPS[:1]
                    + [{"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 300}],
                    "weekdays": [1, 2, 3, 4, 5],
                    "time_start": "16:00",
                    "time_end": "19:00",
                }
            ],
        }
    )
    result = parse_analysis_reply(reply, [created])

    assert result.new == []
    assert result.dropped and "duplicates" in result.dropped[0][1]


# -- covered_by_automation: the hand-built parity rule ----------------------------


def test_covered_requires_every_entity_in_one_automation():
    covers = [("Movie night", frozenset({OFFICE, KITCHEN, "light.stairs"}))]

    assert covered_by_automation(frozenset({OFFICE, KITCHEN}), covers) == "Movie night"
    assert covered_by_automation(frozenset({OFFICE, "light.zzz"}), covers) is None


def test_covered_never_matches_a_single_entity():
    """Every bathroom automation 'uses' the bathroom light — one shared
    entity is not a chain, so it must not drop anything."""
    covers = [("Bathroom light", frozenset({OFFICE, "light.bathroom"}))]

    assert covered_by_automation(frozenset({OFFICE}), covers) is None


def test_covered_first_match_names_the_automation():
    covers = [
        ("Later one", frozenset({OFFICE, KITCHEN})),
        ("First one", frozenset({OFFICE, "light.x"})),
    ]

    assert covered_by_automation(frozenset({OFFICE, "light.x"}), covers) == "First one"
