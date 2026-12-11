"""HA-harness tests for the analyser plumbing (Milestone 5), mocked end to end.

The recorder read and the conversation agent are injected, so these tests
are deterministic: fake history in, fake LLM JSON out, validated candidates
on disk.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import ServiceValidationError

from custom_components.phil9000 import agent as agent_module
from custom_components.phil9000 import analysis
from custom_components.phil9000.analyser import LLM_JSON_OUTPUT_RULE
from custom_components.phil9000.analysis import (
    AnalysisUnavailableError,
    async_run_analysis,
    async_run_recording_pass,
)
from custom_components.phil9000.const import (
    CONF_ENTITIES,
    DOMAIN,
    OPTION_AI_ENABLED,
    OPTION_ANALYSIS_ENABLED,
    OPTION_CUSTOM_PROMPT,
    OPTION_NOTIFY_ENTITY,
    SERVICE_RUN_ANALYSIS,
)
from custom_components.phil9000.models import (
    Behaviour,
    BehaviourStatus,
    BehaviourStep,
    NativeAutomationRecord,
)
from tests.helpers import (
    KITCHEN,
    OFFICE,
    capture_calls,
    end_of_work_day,
    native_env,
    native_rows,
    reload_behaviours,
    seed_behaviours,
    setup_entry,
)

pytest.importorskip("pytest_homeassistant_custom_component")

PROPOSAL = {
    "name": "Evening handoff",
    "description": "Office off then kitchen on in the evening.",
    "steps": [
        {"entity_id": OFFICE, "to_state": "off"},
        {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 240},
    ],
}
LLM_REPLY = f"```json\n{json.dumps([PROPOSAL])}\n```"


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


async def _fake_history():
    day = datetime(2026, 11, 23, tzinfo=UTC)
    return {
        OFFICE: [(day.replace(hour=8), "on"), (day.replace(hour=17, minute=30), "off")],
        KITCHEN: [(day.replace(hour=17, minute=32), "on")],
    }


class FakeAgent:
    """Conversation-agent double that records (agent_id, prompt) calls."""

    def __init__(self, reply: str = LLM_REPLY) -> None:
        self.reply = reply
        self.calls: list[tuple[str | None, str]] = []

    async def __call__(self, hass, agent_id, prompt):  # noqa: ANN001
        self.calls.append((agent_id, prompt))
        return self.reply


async def test_run_analysis_adds_and_persists_candidates(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    notifies = capture_calls(hass, "notify", "send_message")
    entry = await setup_entry(hass, options={OPTION_NOTIFY_ENTITY: "notify.mobile_phone"})
    runtime = hass.data[DOMAIN][entry.entry_id]
    agent = FakeAgent()

    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=agent
    )
    await hass.async_block_till_done()

    assert summary == {"refined": [], "new": ["Evening handoff"]}
    assert agent.calls[0][0] is None  # no agent configured -> default
    assert "binary_sensor.office_presence" in agent.calls[0][1]

    reloaded = reload_behaviours(hass)
    proposed = [b for b in reloaded if b.name == "Evening handoff"]
    assert len(proposed) == 1
    assert proposed[0].status.value == "candidate"
    assert proposed[0].actions == []

    assert len(notifies) == 1
    assert "Proposed 1 new candidate behaviour(s)" in notifies[0].data["message"]

    # Second run with the same answer: deterministic ids deduplicate.
    again = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=agent
    )
    assert again == {"refined": [], "new": []}


async def test_run_analysis_refines_candidate_and_persists(hass: HomeAssistant) -> None:
    candidate = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    candidate.occurrences = 2
    seed_behaviours(hass, candidate)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    update = {
        "id": "end_of_work_day",
        "name": "Work's done",
        "description": "Consistently 17:30, gaps under three minutes.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "off"},
            {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 180},
        ],
        "weekdays": [1, 2, 3, 4, 5],
        "time_start": "17:00",
        "time_end": "18:30",
    }
    agent = FakeAgent(json.dumps({"updates": [update], "new": []}))

    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=agent
    )

    assert summary == {"refined": ["Work's done"], "new": []}
    reloaded = reload_behaviours(hass)
    assert len(reloaded) == 1
    refined = reloaded[0]
    assert refined.name == "Work's done"
    assert refined.steps[1].max_gap_seconds == 180
    assert refined.status.value == "candidate"
    # The support audit (E5) replaces the engine's running tally with the
    # audited count replayed from this run's history: the refined OFFICE-off →
    # kitchen-on sequence appears once in _fake_history.
    assert refined.occurrences == 1
    # On-demand (plan E4): the nightly stores the refinement as evidence only;
    # no draft is authored until the user presses ✨ Propose.
    assert refined.draft is None


async def test_run_analysis_stores_new_candidate_without_draft(hass: HomeAssistant) -> None:
    """On-demand (plan E4): a discovered pattern persists as evidence with NO
    automation draft — it becomes a proposal only when ✨ Propose authors one."""
    seed_behaviours(hass)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent()
    )
    proposed = next(b for b in reload_behaviours(hass) if b.name == "Evening handoff")
    assert proposed.draft is None
    assert proposed.draft_authored_by is None
    # the discovered pattern itself is stored for review and later authoring
    assert [s.entity_id for s in proposed.steps] == [OFFICE, KITCHEN]
    assert proposed.status is BehaviourStatus.CANDIDATE
    # E5: the audit replayed it once against _fake_history, so it survived as a
    # supported candidate with the audited count (phantoms are dropped instead).
    assert proposed.occurrences == 1


async def test_run_analysis_drops_phantom_with_no_support(hass: HomeAssistant) -> None:
    """E5: a pattern the model invents that the recorded history never shows
    (the replay matches zero times) is dropped — a phantom never reaches the
    panel. The drop is logged so the run is not silently empty."""
    seed_behaviours(hass)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log.clear()

    # OFFICE off then kitchen on, but the history has the entities the wrong way
    # round (kitchen never goes on after the office goes off) → zero support.
    phantom = {
        "name": "Phantom",
        "description": "Kitchen off then office on.",
        "steps": [
            {"entity_id": KITCHEN, "to_state": "off"},
            {"entity_id": OFFICE, "to_state": "on", "max_gap_seconds": 120},
        ],
    }
    reply = f"```json\n{json.dumps([phantom])}\n```"
    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent(reply)
    )
    assert summary == {"refined": [], "new": []}
    assert [b for b in reload_behaviours(hass) if b.name == "Phantom"] == []
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("Phantom" in m and "seen 0 times" in m for m in messages)


async def test_nightly_wont_repropose_a_recorded_chain(hass: HomeAssistant, tmp_path) -> None:
    """F1 cross-origin parity (decision E2): a chain the household already
    realised by demonstration is reserved, so the nightly drops the model's
    re-statement of it instead of proposing a duplicate of a live automation."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log.clear()
    # A created RECORDED automation whose demo carries the office-off → kitchen-on
    # chain (no kind key — a recording demo, not a learned pattern demo).
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="rec-existing",
            name="Recorded handoff",
            source="recorded",
            demo={
                "triggers": [
                    {
                        "entity_id": OFFICE,
                        "from_state": "on",
                        "to_state": "off",
                        "at": "2026-11-20T17:30:00+00:00",
                    },
                    {
                        "entity_id": KITCHEN,
                        "from_state": "off",
                        "to_state": "on",
                        "at": "2026-11-20T17:32:00+00:00",
                    },
                ],
                "actions": [],
                "notes": "",
                "entities": [OFFICE, KITCHEN],
            },
        ),
    )
    # The default reply proposes exactly that chain ("Evening handoff").
    summary = await async_run_analysis(
        hass,
        entry,
        runtime,
        history_provider=_fake_history,
        agent_call=FakeAgent(),
        notify=False,
    )
    assert summary == {"refined": [], "new": []}
    assert [b for b in reload_behaviours(hass) if b.name == "Evening handoff"] == []
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("already recorded" in m for m in messages)


# -- candidates covered by existing (hand-built) automations ---------------------


def _ui_automation(
    hass: HomeAssistant,
    alias: str,
    trigger: str,
    targets: list[str],
    *,
    disabled: bool = False,
) -> None:
    """A UI-style automation: a config entry whose data IS the config."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    config_entry = MockConfigEntry(
        domain="automation",
        title=alias,
        data={
            "alias": alias,
            "trigger": [{"platform": "state", "entity_id": trigger, "to": "off"}],
            "action": [{"service": "light.turn_on", "target": {"entity_id": targets}}],
        },
    )
    if disabled:
        config_entry.disabled_by = "user"
    config_entry.add_to_hass(hass)


async def test_candidate_covered_by_a_ui_automation_is_dropped_and_logged(
    hass: HomeAssistant,
) -> None:
    """Hand-built parity: the model proposes a chain an existing automation
    already does with the same entities — dropped, and the log names the
    automation so the reason is auditable."""
    seed_behaviours(hass)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log.clear()
    _ui_automation(hass, "Evening lights", OFFICE, [KITCHEN])

    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent()
    )
    assert summary == {"refined": [], "new": []}
    assert [b for b in runtime.behaviours.values() if b.name == "Evening handoff"] == []
    messages = [e["message"] for e in runtime.analysis_log]
    assert any(
        "Dropped candidate 'Evening handoff'" in m and "Evening lights" in m for m in messages
    )


async def test_disabled_automation_covers_nothing(hass: HomeAssistant) -> None:
    seed_behaviours(hass)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    _ui_automation(hass, "Old evening lights", OFFICE, [KITCHEN], disabled=True)

    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent()
    )
    assert summary == {"refined": [], "new": ["Evening handoff"]}


async def test_partial_entity_overlap_does_not_cover(hass: HomeAssistant) -> None:
    """One shared entity is not 'the same entities together' — an automation
    that only touches the office trigger must not swallow the chain."""
    seed_behaviours(hass)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    _ui_automation(hass, "Office only", OFFICE, ["light.desk_lamp"])

    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent()
    )
    assert summary == {"refined": [], "new": ["Evening handoff"]}


async def test_candidate_covered_by_yaml_file_automation_is_dropped(
    hass: HomeAssistant,
) -> None:
    path = Path(hass.config.path("automations.yaml"))
    original = path.read_text(encoding="utf-8") if path.exists() else None
    path.write_text(
        yaml.safe_dump(
            [
                {
                    "id": "movie-night",
                    "alias": "Projector movie night",
                    "trigger": [{"platform": "state", "entity_id": OFFICE, "to": "off"}],
                    "action": [
                        {
                            "service": "switch.turn_on",
                            "target": {"entity_id": KITCHEN},
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    try:
        seed_behaviours(hass)
        entry = await setup_entry(hass)
        runtime = hass.data[DOMAIN][entry.entry_id]
        runtime.analysis_log.clear()

        summary = await async_run_analysis(
            hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent()
        )
        assert summary == {"refined": [], "new": []}
        messages = [e["message"] for e in runtime.analysis_log]
        assert any(
            "Dropped candidate 'Evening handoff'" in m and "Projector movie night" in m
            for m in messages
        )
    finally:
        if original is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(original, encoding="utf-8")


async def test_run_analysis_stores_uncompilable_pattern(hass: HomeAssistant) -> None:
    """E5 keeps the on-demand promise: a *supported* pattern the deterministic
    compiler would later refuse (a same-entity toggle) is still stored as
    evidence with no draft — nothing is eaten at discovery for being hard to
    express, only phantoms with no support are dropped. The refusal happens at
    Propose time."""
    seed_behaviours(hass)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    # History where the office really does flip on→off within 60s once, so the
    # audit supports the pattern and only the compiler (not the audit) objects.
    async def toggle_history():
        day = datetime(2026, 11, 23, tzinfo=UTC)
        return {OFFICE: [(day.replace(hour=10), "on"), (day.replace(hour=10, minute=1), "off")]}

    toggle = {
        "name": "Toggle pair",
        "description": "Office on then off again.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "on"},
            {"entity_id": OFFICE, "to_state": "off", "max_gap_seconds": 60},
        ],
    }
    reply = f"```json\n{json.dumps([toggle])}\n```"
    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=toggle_history, agent_call=FakeAgent(reply)
    )
    assert summary == {"refined": [], "new": ["Toggle pair"]}
    stored = next(b for b in reload_behaviours(hass) if b.name == "Toggle pair")
    assert stored.occurrences == 1  # audited: supported once
    assert stored.draft is None


async def test_run_analysis_applies_refinement_as_evidence(hass: HomeAssistant) -> None:
    """On-demand: a refinement updates the stored pattern in place and stays
    draftless — there is no compiler gate at discovery any more, so even a
    shape the deterministic build would refuse is accepted as evidence and
    decided at Propose time."""
    candidate = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    seed_behaviours(hass, candidate)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    good = {
        "id": "end_of_work_day",
        "name": "End of work day",
        "description": "Office off then kitchen on.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "off"},
            {"entity_id": KITCHEN, "to_state": "on", "max_gap_seconds": 180},
        ],
    }
    await async_run_analysis(
        hass,
        entry,
        runtime,
        history_provider=_fake_history,
        agent_call=FakeAgent(json.dumps({"updates": [good], "new": []})),
    )
    after_good = reload_behaviours(hass)[0]
    assert after_good.steps[1].max_gap_seconds == 180
    assert after_good.draft is None

    # A restatement as a same-entity toggle is now accepted (no compile gate).
    bad = {
        "id": "end_of_work_day",
        "name": "Work's done?",
        "description": "Office on then off.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "on"},
            {"entity_id": OFFICE, "to_state": "off", "max_gap_seconds": 60},
        ],
    }
    summary = await async_run_analysis(
        hass,
        entry,
        runtime,
        history_provider=_fake_history,
        agent_call=FakeAgent(json.dumps({"updates": [bad], "new": []})),
    )
    assert summary == {"refined": ["Work's done?"], "new": []}
    after = reload_behaviours(hass)[0]
    assert after.name == "Work's done?"
    assert [s.to_state for s in after.steps] == ["on", "off"]
    assert after.draft is None


async def test_run_analysis_ages_out_unseen_candidate(hass: HomeAssistant) -> None:
    """E6 end-to-end: a stored candidate the history stops supporting ages one
    run per night and auto-dismisses at the limit — without the model even
    mentioning it — and the dismissal persists."""
    ghost = Behaviour(
        id="ghost",
        name="Ghost rhythm",
        steps=[
            BehaviourStep(KITCHEN, "off"),  # never goes off in _fake_history
            BehaviourStep(OFFICE, "on", max_gap_seconds=120),
        ],
        status=BehaviourStatus.CANDIDATE,
    )
    seed_behaviours(hass, ghost)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    agent = FakeAgent(json.dumps({"updates": [], "new": []}))  # model says nothing

    for run in range(3):
        await async_run_analysis(
            hass, entry, runtime, history_provider=_fake_history, agent_call=agent
        )
        row = next(b for b in reload_behaviours(hass) if b.id == "ghost")
        if run < 2:
            assert row.status is BehaviourStatus.CANDIDATE
            assert row.empty_runs == run + 1
        else:
            assert row.status is BehaviourStatus.DISMISSED


async def test_run_analysis_flags_created_automation_missing_runs(
    hass: HomeAssistant, tmp_path
) -> None:
    """E6 end-to-end: a created learned automation that has fired far less than
    its pattern recurs in history gets a persisted "press Refine" note and an
    Analysis-log line — without the live automation being touched."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="learned-1",
            name="End of work day",
            source="learned",
            hits=0,  # never fired in Home Assistant
            demo={
                "kind": "pattern",
                "pattern": end_of_work_day().to_dict(),
                "occurrences_at_creation": 2,
            },
        ),
    )
    runtime.analysis_log.clear()

    async def two_day_history():
        hist: dict = {OFFICE: [], KITCHEN: []}
        for day in (datetime(2026, 11, 23, tzinfo=UTC), datetime(2026, 11, 24, tzinfo=UTC)):
            hist[OFFICE] += [(day.replace(hour=8), "on"), (day.replace(hour=17, minute=30), "off")]
            hist[KITCHEN] += [(day.replace(hour=17, minute=32), "on")]
        return hist

    await async_run_analysis(
        hass,
        entry,
        runtime,
        history_provider=two_day_history,
        agent_call=FakeAgent(json.dumps({"updates": [], "new": []})),
    )
    row = next(r for r in native_rows(hass) if r.id == "learned-1")
    assert "seen 2×" in row.feedback and "fired 0" in row.feedback and "Refine" in row.feedback
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("missing runs" in m for m in messages)


async def test_run_analysis_refuses_concurrent_runs(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_running = True

    with pytest.raises(AnalysisUnavailableError, match="already in progress"):
        await async_run_analysis(
            hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent()
        )
    assert runtime.analysis_running is True  # the guard was not clobbered


async def test_in_flight_guard_resets_after_agent_failure(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    async def broken_agent(hass_, agent_id, prompt):  # noqa: ANN001
        raise TimeoutError("agent timed out")

    with pytest.raises(AnalysisUnavailableError, match="agent call failed"):
        await async_run_analysis(
            hass, entry, runtime, history_provider=_fake_history, agent_call=broken_agent
        )
    assert runtime.analysis_running is False


async def test_run_analysis_fails_loudly_on_unparseable_llm_output(
    hass: HomeAssistant,
) -> None:
    """A non-JSON reply is an agent misconfiguration, not "nothing found".

    The old behaviour — treat it as an empty result — hid a broken agent
    (wrong model name on a local LLM server) behind "no new convincing
    patterns" for weeks of runs.
    """
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    babbling = FakeAgent("I'm not sure, maybe something with the kitchen?")
    with pytest.raises(AnalysisUnavailableError) as excinfo:
        await async_run_analysis(
            hass, entry, runtime, history_provider=_fake_history, agent_call=babbling
        )
    assert "not JSON" in str(excinfo.value)
    assert "I'm not sure" in str(excinfo.value)  # the evidence travels with the error
    assert len(babbling.calls) == 2  # the repair retry ran before giving up
    assert len(reload_behaviours(hass)) == 1  # store untouched


async def test_run_analysis_fails_loudly_on_empty_llm_output(
    hass: HomeAssistant,
) -> None:
    # A reasoning model can burn its whole max-tokens budget on hidden
    # thinking and produce no content at all — same visibility rules.
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    with pytest.raises(AnalysisUnavailableError, match="empty reply"):
        await async_run_analysis(
            hass,
            entry,
            runtime,
            history_provider=_fake_history,
            agent_call=FakeAgent("   "),
        )


# -- the ai_task agent route ------------------------------------------------------


async def test_ai_task_agent_is_routed_and_parsed(hass: HomeAssistant, monkeypatch) -> None:
    """An ai_task.* agent goes through the structured-data route.

    The seam is stubbed (probatio/ai_task are HA-runtime deps); the routing
    and the handoff into the standard reply parser are what's under test.
    """
    from custom_components.phil9000 import analysis

    calls: list[tuple[str, str]] = []

    async def fake_ai_task(hass, agent_id, prompt):  # noqa: ANN001, ARG001
        calls.append((agent_id, prompt))
        return json.dumps(
            {
                "updates": [],
                "new": [
                    {
                        "name": "Evening handoff",
                        "description": "Office off then kitchen on.",
                        "steps": [
                            {"entity_id": OFFICE, "to_state": "off"},
                            {"entity_id": KITCHEN, "to_state": "on"},
                        ],
                    }
                ],
            }
        )

    monkeypatch.setattr(agent_module, "_async_call_ai_task_agent", fake_ai_task)
    reply = await agent_module.async_call_agent(hass, "ai_task.strix_halo", "PROMPT")
    assert calls == [("ai_task.strix_halo", "PROMPT")]
    result = analysis.parse_analysis_reply(reply, existing=[])
    assert [b.name for b in result.new] == ["Evening handoff"]


async def test_ai_task_agent_error_maps_to_unavailable(hass: HomeAssistant, monkeypatch) -> None:
    from custom_components.phil9000 import analysis

    async def failing(hass, agent_id, prompt):  # noqa: ANN001, ARG001
        raise analysis.AnalysisUnavailableError("AI task agent call failed: boom")

    monkeypatch.setattr(agent_module, "_async_call_ai_task_agent", failing)
    with pytest.raises(AnalysisUnavailableError, match="boom"):
        await agent_module.async_call_agent(hass, "ai_task.strix_halo", "PROMPT")


async def test_run_analysis_service_reports_unavailable_recorder(
    hass: HomeAssistant,
) -> None:
    seed_behaviours(hass, end_of_work_day())
    await setup_entry(hass)
    assert hass.services.has_service(DOMAIN, SERVICE_RUN_ANALYSIS)

    # No recorder in the test harness -> friendly validation error, not a crash.
    with pytest.raises(ServiceValidationError) as excinfo:
        await hass.services.async_call(DOMAIN, SERVICE_RUN_ANALYSIS, {}, blocking=True)
    assert "recorder" in str(excinfo.value)


async def test_analysis_history_provider_error_maps_to_unavailable(
    hass: HomeAssistant,
) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    async def empty_history():
        return {}

    with pytest.raises(AnalysisUnavailableError):
        await async_run_analysis(
            hass,
            entry,
            runtime,
            history_provider=empty_history,
            agent_call=FakeAgent(),
        )


async def test_nightly_option_setups_cleanly(hass: HomeAssistant) -> None:
    # Enabling nightly analysis must not error during entry setup (the
    # scheduled job itself fires on real time changes, not in tests).
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass, options={OPTION_ANALYSIS_ENABLED: True})
    assert entry.entry_id in hass.data[DOMAIN]


async def test_agent_call_times_out_and_frees_the_guard(hass: HomeAssistant, monkeypatch) -> None:
    """A hung conversation agent must not hold the in-flight guard forever."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    async def hang(call):  # noqa: ANN001, ARG001
        await asyncio.sleep(5)

    hass.services.async_register(
        "conversation", "process", hang, supports_response=SupportsResponse.ONLY
    )
    monkeypatch.setattr("custom_components.phil9000.agent.AGENT_TIMEOUT_SECONDS", 0.05)

    with pytest.raises(AnalysisUnavailableError, match="timed out"):
        await async_run_analysis(hass, entry, runtime, history_provider=_fake_history, notify=False)
    await hass.async_block_till_done()
    assert not runtime.analysis_running  # later runs are not blocked
    assert runtime.analysis_log[-1]["level"] == "error"


# -- the analysis run log (panel's "Analysis log" card) -------------------------


async def test_analysis_log_records_a_readable_run(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log.clear()  # the store is persisted across tests by design
    pushes: list[dict] = []
    runtime.analysis_log_subscribers.append(pushes.append)

    await async_run_analysis(
        hass,
        entry,
        runtime,
        history_provider=_fake_history,
        agent_call=FakeAgent(),
        notify=False,
    )
    await hass.async_block_till_done()

    messages = [e["message"] for e in runtime.analysis_log]
    assert messages[0] == "Run started (manual)"
    assert any(m.startswith("Collected 3 state changes from 2 entities") for m in messages)
    # The user sees what's about to happen (and that waiting is normal)
    # before the slow LLM call starts.
    sending = next(m for m in messages if m.startswith("Sending the summary ("))
    assert "can take a few minutes" in sending
    assert messages.index(sending) > messages.index(
        next(m for m in messages if m.startswith("Collected"))
    )
    assert messages[-1].startswith("Finished in ")
    assert "proposed Evening handoff" in messages[-1]
    assert all(e["level"] == "info" for e in runtime.analysis_log)
    datetime.fromisoformat(runtime.analysis_log[-1]["at"])  # panel-parsable stamp
    # Entries carry the post-event run state: in flight from "Run started"
    # until "Finished", done after it (the panel's running status keys on it).
    assert runtime.analysis_log[0]["running"] is True
    assert all(e["running"] is True for e in runtime.analysis_log[:-1])
    assert runtime.analysis_log[-1]["running"] is False

    # Live push mirrors the buffer (start, progress, finish).
    assert [e["message"] for e in pushes] == messages
    assert all("running" in e for e in pushes)


async def test_analysis_log_records_failures_as_errors(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log.clear()

    async def empty_history():
        return {}

    with pytest.raises(AnalysisUnavailableError):
        await async_run_analysis(
            hass,
            entry,
            runtime,
            history_provider=empty_history,
            agent_call=FakeAgent(),
            notify=False,
            trigger="nightly",
        )

    assert runtime.analysis_log[0]["message"] == "Run started (nightly)"
    last = runtime.analysis_log[-1]
    assert last["level"] == "error"
    assert "no recorded history" in last["message"]
    assert last["running"] is False  # terminal lines say the run is over
    assert not runtime.analysis_running  # failed runs leave no stale guard


async def test_analysis_log_survives_restart(hass: HomeAssistant) -> None:
    # A candidate: what the nightly actually stores.
    seed_behaviours(hass, end_of_work_day(status=BehaviourStatus.CANDIDATE))
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log.clear()  # known starting state (the store persists by design)
    await async_run_analysis(
        hass,
        entry,
        runtime,
        history_provider=_fake_history,
        agent_call=FakeAgent(),
        notify=False,
    )
    await hass.async_block_till_done()  # the run's log write is awaited in finally
    assert runtime.analysis_log

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    fresh = hass.data[DOMAIN][entry.entry_id]
    assert fresh.analysis_log is not runtime.analysis_log
    assert [e["message"] for e in fresh.analysis_log] == [
        e["message"] for e in runtime.analysis_log
    ]


async def test_analysis_log_buffer_is_capped(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_log_store = None  # memory only: this tests the ring buffer

    from custom_components.phil9000.analysis import log_run
    from custom_components.phil9000.const import ANALYSIS_LOG_LIMIT

    for i in range(ANALYSIS_LOG_LIMIT + 10):
        log_run(runtime, "info", f"line {i}")

    assert len(runtime.analysis_log) == ANALYSIS_LOG_LIMIT
    assert runtime.analysis_log[0]["message"] == "line 10"  # oldest dropped first
    assert runtime.analysis_log[-1]["message"] == f"line {ANALYSIS_LOG_LIMIT + 9}"


async def test_skip_line_is_persisted_without_a_run(hass: HomeAssistant) -> None:
    """The 'already in progress' log line survives a restart too."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.analysis_running = True  # simulate an in-flight run

    with pytest.raises(AnalysisUnavailableError, match="already in progress"):
        await async_run_analysis(hass, entry, runtime, notify=False)

    from custom_components.phil9000.const import ANALYSIS_LOG_FILE
    from custom_components.phil9000.yaml_store import AnalysisLogStore

    store = AnalysisLogStore(hass.config.path("phil9000", ANALYSIS_LOG_FILE))
    loaded = await hass.async_add_executor_job(store.load)
    assert loaded, "the skip line must reach the file without a full run"
    assert loaded[-1]["message"].startswith("Skipped")


async def test_custom_prompt_reaches_the_agent(hass: HomeAssistant) -> None:
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(
        hass,
        options={
            OPTION_NOTIFY_ENTITY: "notify.mobile_phone",
            OPTION_CUSTOM_PROMPT: "HOUSE HISTORY: {summary}\nKNOWN: {known}\nReply JSON.",
        },
    )
    runtime = hass.data[DOMAIN][entry.entry_id]
    agent = FakeAgent()

    await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=agent, notify=False
    )

    assert agent.calls[0][1].startswith(LLM_JSON_OUTPUT_RULE)  # then the custom template
    assert "HOUSE HISTORY:" in agent.calls[0][1]
    assert "KNOWN:" in agent.calls[0][1]
    assert "binary_sensor.office_presence" in agent.calls[0][1]  # {summary} expanded


# -- event ring in the analysis context ---------------------------------------


def _recent_press_at(minute: int = 0) -> str:
    """A ring-row timestamp safely inside the nightly's default 7-day window.

    The digest folds ring rows with ``since = now - lookback days``; a
    hard-coded date silently ages out of that window and the test starts
    failing days after it was written (these two did). The time of day is
    pinned to 22:00 so the ``toggle@22:00`` digest assertion holds.
    """
    moment = (datetime.now(UTC) - timedelta(days=1)).replace(
        hour=22, minute=minute, second=0, microsecond=0
    )
    return moment.isoformat()


async def test_button_presses_fold_into_the_digest(hass: HomeAssistant) -> None:
    """The recorder never holds presses; the ring is how the LLM sees them."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, KITCHEN, "event"]})
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    runtime.event_rows.extend(
        [
            {
                "entity_id": "event.bedside_button",
                "at": _recent_press_at(),
                "old_state": None,
                "new_state": "toggle",
                "event": True,
            },
            # Muted after capture: must not leak into the digest.
            {
                "entity_id": "event.muted_cam_motion",
                "at": _recent_press_at(minute=5),
                "old_state": None,
                "new_state": "motion",
                "event": True,
            },
        ]
    )
    runtime.subscriptions.excluded.add("event.muted_cam_motion")

    agent = FakeAgent()
    await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=agent, notify=False
    )
    prompt = agent.calls[0][1]
    assert "event.bedside_button" in prompt
    assert "toggle@22:00" in prompt
    assert "event.muted_cam_motion" not in prompt
    assert any("button presses" in e["message"] for e in runtime.analysis_log)


async def test_presses_alone_are_enough_history(hass: HomeAssistant) -> None:
    """A brand-new install with no recorder rows can still be analysed."""
    entry = await setup_entry(hass, data={CONF_ENTITIES: ["event"]})
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.clear()  # the phpc config dir is shared between tests
    runtime.event_rows.append(
        {
            "entity_id": "event.bedside_button",
            "at": _recent_press_at(),
            "old_state": None,
            "new_state": "toggle",
            "event": True,
        }
    )

    async def empty_history():
        return {}

    agent = FakeAgent()
    await async_run_analysis(
        hass, entry, runtime, history_provider=empty_history, agent_call=agent, notify=False
    )
    assert "event.bedside_button" in agent.calls[0][1]


# -- the recorded proposal surfaces like an analysis candidate ----------------


NATIVE_YAML = (
    "alias: Evening handoff\n"
    "triggers:\n  - platform: state\n    entity_id: " + OFFICE + "\n"
    '    to: "on"\n'
    "actions:\n  - action: switch.turn_on\n    target:\n      entity_id: switch.desk\n"
)

ENRICH_REPLY = (
    '{"alias": "Evening handoff", "description": "Desk on after the office.", '
    '"conditions": [], "actions": []}'
)


async def test_recording_proposal_stages_a_native_automation(hass: HomeAssistant) -> None:
    """Propose → a staged automation COPIED from the demonstration (the
    deterministic skeleton) with the model's enrichment folded in — nothing
    enters the engine and nothing is written to HA. Create is the only door."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")  # the service must exist to be allowed
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture("action", "switch.desk", "off", "on", at)
    runtime.recording.notes = "evenings"

    agent = _ScriptedAgent([ENRICH_REPLY, NATIVE_YAML])
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert proposal["native"] is True
    assert proposal["name"] == "Evening handoff"  # from the enrichment's alias
    assert "note" not in proposal  # the enrichment was accepted
    # The config is the deterministic compile's, not the model's — every
    # skeleton trigger/action survives the fold verbatim (v0.20.0: authored
    # is not an option; the validator normalises around them, hence
    # containment rather than equality).
    from custom_components.phil9000.proposal import containment_errors
    from custom_components.phil9000.recording import direct_native_automation

    skeleton = direct_native_automation(
        runtime.recording, press_triggers=runtime.press_triggers, require_actions=False
    )
    assert containment_errors(proposal["config"], skeleton) == []
    assert runtime.recording.proposal_id == proposal["automation_id"]
    assert str(runtime.recording.proposal_id).startswith("rec-")
    assert any(OFFICE in line for line in proposal["summary"])
    assert "triggers:" in proposal["yaml"]
    # The prompt shows the skeleton and demands only a JSON add-on back.
    assert "ALREADY written the automation" in agent.calls[0][1]
    assert '"conditions"' in agent.calls[0][1]
    # HA will run it — nothing engine-side, no rec- rows pile up.
    assert not [bid for bid in runtime.behaviours if bid.startswith("rec-")]

    messages = [e["message"] for e in runtime.analysis_log]
    assert any(m.startswith("Sending the demonstration") for m in messages)
    assert any(m.startswith("Recording proposal started") for m in messages)
    assert any(m.startswith("Recording proposal finished") for m in messages)

    # A refinement rewrites the SAME staged proposal as full YAML (the
    # escape hatch): the user's word outranks the recording. No piling up.
    proposal_id = runtime.recording.proposal_id
    await async_run_recording_pass(hass, entry, runtime, message="only weekdays", agent_call=agent)
    assert runtime.recording.proposal_id == proposal_id
    assert "only weekdays" in agent.calls[-1][1]  # the wording reached the model
    assert not [bid for bid in runtime.behaviours if bid.startswith("rec-")]


async def test_staging_aborts_when_the_recording_changed_during_the_pass(
    hass: HomeAssistant, tmp_path
) -> None:
    """Review #4 F2 regression: a Create or Discard on another connection
    during the model's turn used to strand the result — the proposal was
    staged into the very session Create had just cleared, silently losing it
    (and the card disagreed with itself). Staging now takes the runtime's
    recording command lock and re-checks a structural baseline: the session
    must be untouched since the model was asked."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture("action", "switch.desk", "off", "on", at)

    async def discard_while_thinking(_hass, _agent_id, _prompt) -> str:
        runtime.recording.clear()  # the user hits Discard on another tab
        return NATIVE_YAML

    with pytest.raises(AnalysisUnavailableError):
        await async_run_recording_pass(hass, entry, runtime, agent_call=discard_while_thinking)
    assert runtime.recording.proposal is None
    assert runtime.recording.proposal_id is None


# -- the AI master switch -----------------------------------------------------


async def test_recording_propose_retries_when_the_reply_is_not_json(
    hass: HomeAssistant,
) -> None:
    """A prose reply (HA's ai_task persona makes small models analyze instead
    of emitting JSON) gets one reformat retry that re-sends the FULL original
    instructions with the failure stated — so the enrichment can be produced
    on the second try."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture("action", "switch.desk", "off", "on", at)

    agent = _ScriptedAgent(
        [
            "Let me analyze the demonstration carefully.\n\n**Triggers recorded:** 1. …",
            ENRICH_REPLY,
        ]
    )
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert proposal["name"] == "Evening handoff"
    assert len(agent.calls) == 2
    # The retry carries the failure note AND the full original instructions.
    assert "not valid JSON" in agent.calls[1][1]
    assert "ALREADY written the automation" in agent.calls[1][1]
    # The recovery is visible in the analysis log, not silent.
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("The reply was not JSON — asking the agent to reformat" in m for m in messages)


async def test_recording_propose_persistent_prose_falls_back_to_the_skeleton(
    hass: HomeAssistant,
) -> None:
    """A garnish must never sink a valid demonstration: when every reply is
    prose, the run stages the automation EXACTLY as demonstrated, loudly
    (a warning plus a note on the proposal) rather than failing."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture("action", "switch.desk", "off", "on", at)

    agent = FakeAgent("I'm not sure what you demonstrated, honestly.")
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)

    assert "enhancement was refused" in proposal["note"]
    assert "exactly what was demonstrated" in proposal["note"]
    # The plain skeleton is staged: the demonstrated build, nothing invented.
    assert "no_such" not in str(proposal["config"]) and proposal["config"]["actions"]
    assert proposal["name"] != "I'm not sure what you demonstrated"
    # The give-up is loud: json-repair retry + enrichment repair retry, and a
    # warning line naming both refusals.
    assert len(agent.calls) == 3
    messages = [e["message"] for e in runtime.analysis_log]
    warnings = [e for e in runtime.analysis_log if e["level"] == "warning"]
    assert any("refused twice" in e["message"] for e in warnings)
    assert any(m.startswith("Recording proposal finished") for m in messages)


# -- refining created recorded automations ---------------------------------------


async def test_native_refine_persists_under_the_command_lock(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Review #5 F2 coverage ported to the native pass (refactor 1.8 deleted
    the legacy refine this test was written against): the staging persist
    must run INSIDE runtime.recording_command() — a panel command must not
    slip in and mutate the session while the executor serialises it (torn
    snapshot)."""
    import custom_components.phil9000.automation_writer as writer
    from custom_components.phil9000.analysis import async_run_native_refine

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="nat-lock01",
            name="TV pause light",
            source="recorded",
            demo={"entities": [OFFICE, "switch.desk"]},
        ),
    )

    async def _fake_get_item(_hass: object, item_id: str) -> dict:
        return {"id": item_id, "triggers": [], "actions": []}

    monkeypatch.setattr(writer, "async_get_item", _fake_get_item)

    saved_with_cmd_lock: list[bool] = []
    real_save = runtime.recording_store.save

    def watched_save(session: object) -> None:
        # The save runs on an executor thread; .locked() is plain state.
        saved_with_cmd_lock.append(runtime._recording_cmd_lock.locked())
        real_save(session)

    monkeypatch.setattr(runtime.recording_store, "save", watched_save)

    agent = FakeAgent(NATIVE_YAML)
    await async_run_native_refine(
        hass, entry, runtime, "nat-lock01", "make it dimmer", agent_call=agent
    )
    assert saved_with_cmd_lock  # the staging persist fired
    assert all(saved_with_cmd_lock)  # …and every time, under the command lock


async def test_native_refine_failure_clears_running_banner(
    hass: HomeAssistant, monkeypatch
) -> None:
    """F4 regression for the NATIVE refine pass too: a failed refine (here an
    agent that never returns YAML) must leave running=False with a terminal
    error entry, and clear any parked session — the same invariant the
    engine-behaviour refine now shares via the llm_pass harness."""
    import custom_components.phil9000.automation_writer as writer
    from custom_components.phil9000.analysis import async_run_native_refine

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    runtime.analysis_log.clear()
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="nat-refine1", name="TV pause light", source="recorded", demo={"entities": [OFFICE]}
        ),
    )

    # The live item exists in automations.yaml (so the refine gets that far).
    async def _fake_get_item(_hass: object, item_id: str) -> dict:
        return {"id": item_id, "triggers": [], "actions": []}

    monkeypatch.setattr(writer, "async_get_item", _fake_get_item)

    agent = FakeAgent("not YAML, not an automation, just prose")
    with pytest.raises(AnalysisUnavailableError):
        await async_run_native_refine(
            hass, entry, runtime, "nat-refine1", "make it dimmer", agent_call=agent
        )
    assert runtime.analysis_running is False
    assert runtime.analysis_log[-1]["level"] == "error"
    assert runtime.analysis_log[-1]["running"] is False


async def test_analysis_refuses_when_ai_is_disabled(hass: HomeAssistant) -> None:
    """OPTION_AI_ENABLED off = pure matching: no analysis, no propose."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(
        hass, options={OPTION_AI_ENABLED: False, OPTION_NOTIFY_ENTITY: "notify.mobile_phone"}
    )
    runtime = hass.data[DOMAIN][entry.entry_id]
    with pytest.raises(AnalysisUnavailableError, match="AI is disabled"):
        await async_run_analysis(
            hass, entry, runtime, history_provider=_fake_history, agent_call=FakeAgent()
        )
    with pytest.raises(AnalysisUnavailableError, match="AI is disabled"):
        await async_run_recording_pass(hass, entry, runtime, agent_call=FakeAgent())


async def test_nightly_respects_created_learned_rows_and_drops_hallucinations(
    hass: HomeAssistant, tmp_path
) -> None:
    """Phase 3 nightly: created learned patterns are known, invented entities drop.

    The reply restates a pattern that already became a native automation and
    proposes one using an entity the household never observed. The parser
    must drop both (analysis log shows why), and the created pattern must
    appear in the prompt's "known" list so the model itself avoids it.
    """
    from pathlib import Path

    from custom_components.phil9000.analyser import behaviour_signature
    from custom_components.phil9000.models import Behaviour, BehaviourStep, NativeAutomationRecord
    from custom_components.phil9000.yaml_store import NativeAutomationStore

    # Own config dir: the default testing_config is shared across tests.
    native_env(hass, tmp_path)

    created = Behaviour(
        id="llm-created1",
        name="Evening handoff",
        description="Office off then kitchen on in the evening.",
        steps=[
            BehaviourStep(OFFICE, "off"),
            BehaviourStep(KITCHEN, "on", max_gap_seconds=240),
        ],
        status=BehaviourStatus.CONFIRMED,
    )
    NativeAutomationStore(Path(hass.config.path("phil9000", "native_automations.yaml"))).save(
        [
            NativeAutomationRecord(
                id=created.id,
                name=created.name,
                demo={
                    "kind": "pattern",
                    "pattern": created.to_dict(),
                    "signature": behaviour_signature(created),
                },
                source="learned",
            )
        ]
    )

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    duplicate = dict(PROPOSAL)
    hallucinated = {
        "name": "Hallway ping",
        "description": "Something with a lamp nobody observes.",
        "steps": [
            {"entity_id": OFFICE, "to_state": "off"},
            {"entity_id": "light.hallway", "to_state": "on"},
        ],
    }
    agent = FakeAgent(json.dumps({"updates": [], "new": [duplicate, hallucinated]}))

    summary = await async_run_analysis(
        hass, entry, runtime, history_provider=_fake_history, agent_call=agent
    )
    await hass.async_block_till_done()

    assert summary == {"refined": [], "new": []}
    assert "llm-created1" in agent.calls[0][1]  # the prompt knows it
    log_text = " ".join(str(entry["message"]) for entry in runtime.analysis_log)
    assert "duplicates" in log_text
    assert "light.hallway" in log_text
    # nothing new was ingested (legacy seed rows, if any, are not ours here)
    assert [b.id for b in reload_behaviours(hass) if b.id.startswith("llm-")] == []


# -- the authoring seam: learned proposals, the same switch as recorded -------


def _learned_candidate() -> Behaviour:
    behaviour = end_of_work_day(status=BehaviourStatus.CANDIDATE)
    behaviour.actions = []  # placeholder path (tolerated even if the service is absent)
    return behaviour


class _ExplodingAgent:
    """A model that must never be reached in a deterministic run."""

    async def __call__(self, hass, agent_id, prompt):  # noqa: ANN001
        raise AssertionError("the model must not be consulted in deterministic mode")


async def test_author_learned_without_a_model_is_deterministic(hass: HomeAssistant) -> None:
    """No LLM route = the deterministic build, and the agent is never called."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    assert runtime.llm_available is False
    behaviour = _learned_candidate()
    runtime.behaviours[behaviour.id] = behaviour

    result = await analysis.async_author_learned(
        hass, entry, runtime, behaviour, agent_call=_ExplodingAgent()
    )
    assert result["authored_by"] == "deterministic"
    assert behaviour.draft_authored_by == "deterministic"
    assert OFFICE in result["yaml"]  # triggers on the pattern's own entity
    assert any(b.id == behaviour.id and b.draft for b in reload_behaviours(hass))


async def test_author_learned_forces_deterministic_even_with_a_model(
    hass: HomeAssistant,
) -> None:
    """A configured model, but the user chose 'Build from what I have'."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.llm_available = True
    behaviour = _learned_candidate()
    runtime.behaviours[behaviour.id] = behaviour

    result = await analysis.async_author_learned(
        hass,
        entry,
        runtime,
        behaviour,
        mode="deterministic",
        agent_call=_ExplodingAgent(),
    )
    assert result["authored_by"] == "deterministic"


async def test_author_learned_uses_the_model_when_available(hass: HomeAssistant) -> None:
    """Default mode + a route = the model writes YAML, validated against the
    pattern's own entities, and the draft records the model as its author."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.llm_available = True
    behaviour = _learned_candidate()
    runtime.behaviours[behaviour.id] = behaviour

    # KITCHEN (the last step) carries the trigger; the earlier office step
    # is a condition — the shape the equivalence gate enforces.
    model_yaml = (
        "triggers:\n  - platform: state\n    entity_id: " + KITCHEN + '\n    to: "on"\n'
        "conditions:\n  - condition: template\n    value_template: \"{{ states['"
        + OFFICE
        + "'].state == 'off' }}\"\n"
        "actions:\n  - action: persistent_notification.create\n    data:\n      message: hi\n"
    )
    agent = FakeAgent(model_yaml)
    result = await analysis.async_author_learned(hass, entry, runtime, behaviour, agent_call=agent)
    assert result["authored_by"] == "llm"
    assert behaviour.draft_authored_by == "llm"
    assert len(agent.calls) == 1
    assert "persistent_notification.create" in result["yaml"]
    # the prompt was grounded in the pattern's entities and its schedule
    assert OFFICE in agent.calls[0][1] and KITCHEN in agent.calls[0][1]
    assert "weekdays mon,tue,wed,thu,fri" in agent.calls[0][1]


async def test_author_learned_model_refusal_falls_back_loudly(hass: HomeAssistant) -> None:
    """A model that keeps proposing an undemonstrated entity is refused twice,
    then the deterministic build runs — and the card and log say so."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.llm_available = True
    behaviour = _learned_candidate()
    runtime.behaviours[behaviour.id] = behaviour

    bad_yaml = (
        'triggers:\n  - platform: state\n    entity_id: light.halll\n    to: "on"\n'
        "actions:\n  - action: persistent_notification.create\n    data:\n      message: hi\n"
    )
    agent = FakeAgent(bad_yaml)
    result = await analysis.async_author_learned(hass, entry, runtime, behaviour, agent_call=agent)
    assert result["authored_by"] == "deterministic (fallback)"
    assert behaviour.draft_authored_by == "deterministic (fallback)"
    assert len(agent.calls) == 2  # first attempt + one repair, then give up
    assert OFFICE in result["yaml"]  # the deterministic compile, on the real trigger
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("refused" in m and "pattern directly" in m for m in messages)


async def test_author_learned_tolerated_draft_is_the_normalised_config(
    hass: HomeAssistant,
) -> None:
    """F1 regression: when the only refusal is the absent placeholder
    notification service, the tolerated draft must be the validator's
    NORMALISED config — not the model's raw YAML, whose own id/alias would
    survive into the draft (and override PHIL9000's in any commit built as
    {"id":…, "alias":…, **config}) and whose un-fixed mode/weekdays would
    preview something Create will not write."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.llm_available = True
    # The one tolerated defect: no placeholder notification service.
    hass.services.async_remove("persistent_notification", "create")
    behaviour = _learned_candidate()
    runtime.behaviours[behaviour.id] = behaviour

    model_yaml = (
        "id: model-picked-id\nalias: Model picked alias\nmode: single\n"
        "triggers:\n  - platform: state\n    entity_id: " + KITCHEN + '\n    to: "on"\n'
        "actions:\n  - action: persistent_notification.create\n    data:\n      message: hi\n"
    )
    result = await analysis.async_author_learned(
        hass, entry, runtime, behaviour, agent_call=FakeAgent(model_yaml)
    )
    assert result["authored_by"] == "llm"
    draft = behaviour.draft
    assert draft is not None
    assert "id" not in draft and "alias" not in draft  # PHIL9000's to set at Create
    assert draft["mode"] == "single"  # the validator's normalised form is what lands


class _FlakyAgent:
    """Answers once, then the transport dies — every retry site must wrap it
    into the shared friendly AnalysisUnavailableError (the websocket
    handlers only catch that one; a raw error reaches the panel as an opaque
    "Unknown error")."""

    def __init__(self, first: str) -> None:
        self.first = first
        self.calls = 0

    async def __call__(self, hass, agent_id, prompt):  # noqa: ANN001
        self.calls += 1
        if self.calls == 1:
            return self.first
        raise RuntimeError("connection reset")


async def test_recording_refusal_retry_wraps_a_transport_failure(
    hass: HomeAssistant,
) -> None:
    """F2 regression: the recording pass's refusal-repair retry must go
    through _ask_agent like every other call."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture("action", "switch.desk", "off", "on", at)

    refused = NATIVE_YAML.replace(OFFICE, "light.halll")  # never demonstrated
    agent = _FlakyAgent(refused)
    with pytest.raises(AnalysisUnavailableError, match="agent call failed: connection reset"):
        await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    assert agent.calls == 2


async def test_native_refine_yaml_retry_wraps_a_transport_failure(
    hass: HomeAssistant, monkeypatch
) -> None:
    """F2 regression for the shared negotiation loop's retry: a transport
    failure on the re-ask reads the same as everywhere else."""
    import custom_components.phil9000.automation_writer as writer
    from custom_components.phil9000.analysis import async_run_native_refine

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    runtime.analysis_log.clear()
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="nat-refine2", name="TV pause light", source="recorded", demo={"entities": [OFFICE]}
        ),
    )

    async def _fake_get_item(_hass: object, item_id: str) -> dict:
        return {"id": item_id, "triggers": [], "actions": []}

    monkeypatch.setattr(writer, "async_get_item", _fake_get_item)

    agent = _FlakyAgent("prose again, no YAML anywhere")
    with pytest.raises(AnalysisUnavailableError, match="agent call failed: connection reset"):
        await async_run_native_refine(
            hass, entry, runtime, "nat-refine2", "make it dimmer", agent_call=agent
        )
    assert agent.calls == 2
    assert runtime.analysis_running is False


async def test_native_refine_refusal_gets_one_shared_retry(
    hass: HomeAssistant, monkeypatch
) -> None:
    """F2 consolidation: a refused revision now gets the same one repair
    retry (full brief restated) that the recording pass has — refine used to
    fail hard on its first refusal, the third variant of the same protocol.
    All three passes run _negotiate_automation now."""
    import custom_components.phil9000.automation_writer as writer
    from custom_components.phil9000.analysis import async_run_native_refine

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    runtime.analysis_log.clear()
    capture_calls(hass, "switch", "turn_on")  # the retry's action must exist
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="nat-refine3",
            name="TV pause light",
            source="recorded",
            demo={"entities": [OFFICE, "switch.desk"]},
        ),
    )

    async def _fake_get_item(_hass: object, item_id: str) -> dict:
        return {"id": item_id, "triggers": [], "actions": []}

    monkeypatch.setattr(writer, "async_get_item", _fake_get_item)

    class WrongThenRight:
        def __init__(self, bad: str) -> None:
            self.bad = bad
            self.prompts: list[str] = []

        async def __call__(self, hass, agent_id, prompt):  # noqa: ANN001
            self.prompts.append(prompt)
            return self.bad if len(self.prompts) == 1 else NATIVE_YAML

    agent = WrongThenRight(NATIVE_YAML.replace(OFFICE, "light.halll"))  # never demonstrated
    staged = await async_run_native_refine(
        hass, entry, runtime, "nat-refine3", "make it dimmer", agent_call=agent
    )

    assert len(agent.prompts) == 2
    # The retry carried the refusal evidence AND the full original brief.
    assert "was refused" in agent.prompts[1] and "light.halll" in agent.prompts[1]
    assert staged["automation_id"] == "nat-refine3"
    assert "light.halll" not in staged["yaml"] and OFFICE in staged["yaml"]
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("refused" in m and "asking again" in m for m in messages)


# -- the demonstration is the contract (proposal equivalence) ----------------


class _ScriptedAgent:
    """Answers with a prepared reply per call; the last reply repeats."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.calls: list[tuple[str | None, str]] = []

    async def __call__(self, hass, agent_id, prompt):  # noqa: ANN001
        self.calls.append((agent_id, prompt))
        return self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]


async def _demo_handoff_session(hass: HomeAssistant, runtime, light: bool = False) -> None:
    """One recorded trigger (office off→on) and its action(s)."""
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    if light:
        capture_calls(hass, "light", "turn_on")
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture("action", "switch.desk", "off", "on", at)
    if light:
        runtime.recording.capture("action", "light.kitchen", "off", "on", at)


async def test_recording_proposal_steps_down_to_the_model_pairing(
    hass: HomeAssistant,
) -> None:
    """An ambiguous toggle demo is paired by the model, then built by PHIL9000.

    The deterministic compile stays the primary author: it refuses the
    two-phase shape, the model is asked only *which recorded action answers
    which recorded press*, and the compiler still writes the `choose` from
    its own triggers, conditions and action entries.
    """
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "input_boolean", "turn_on")
    capture_calls(hass, "input_boolean", "turn_off")
    at = datetime(2026, 12, 9, 17, 23, 21, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", "event.beehive_button_action", "", "on", at)
    runtime.recording.capture(
        "trigger", "event.beehive_button_action", "on", "off", at + timedelta(seconds=1)
    )
    runtime.recording.set_mode("action")
    runtime.recording.capture(
        "action",
        "input_boolean.beehive_occupied",
        "off",
        "on",
        at + timedelta(seconds=35),
    )
    runtime.recording.capture(
        "action",
        "input_boolean.beehive_occupied",
        "on",
        "off",
        at + timedelta(seconds=37),
    )
    runtime.recording.notes = "when button on occupied on, when button off occupied off"

    agent = _ScriptedAgent(['{"pairing": {"p1": [0], "p2": [1]}}', ENRICH_REPLY])
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    branches = proposal["config"]["actions"][0]["choose"]
    assert [branch["sequence"][0]["action"] for branch in branches] == [
        "input_boolean.turn_on",
        "input_boolean.turn_off",
    ]
    # The pairing is loud: the card says the model grouped it.
    assert "ambiguous" in proposal["note"]
    # The prompt asked the narrow question, with the notes as the clue.
    assert '"pairing"' in agent.calls[0][1]
    assert "occupied on" in agent.calls[0][1]
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("the model paired each recorded action" in m for m in messages)


async def test_recording_proposal_pairing_refusal_falls_back_to_the_refusal(
    hass: HomeAssistant,
) -> None:
    """An unusable pairing never stages anything: today's refusal stands."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "input_boolean", "turn_on")
    capture_calls(hass, "input_boolean", "turn_off")
    at = datetime(2026, 12, 9, 17, 23, 21, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", "event.beehive_button_action", "", "on", at)
    runtime.recording.capture(
        "trigger", "event.beehive_button_action", "on", "off", at + timedelta(seconds=1)
    )
    runtime.recording.set_mode("action")
    runtime.recording.capture(
        "action",
        "input_boolean.beehive_occupied",
        "off",
        "on",
        at + timedelta(seconds=35),
    )
    runtime.recording.capture(
        "action",
        "input_boolean.beehive_occupied",
        "on",
        "off",
        at + timedelta(seconds=37),
    )

    # Both actions assigned to the same press: dropped from the other.
    agent = _ScriptedAgent(['{"pairing": {"p1": [0, 1], "p2": []}}'])
    with pytest.raises(AnalysisUnavailableError, match="both halves of a toggle pair"):
        await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    assert runtime.recording.proposal is None


async def test_recording_proposal_hard_refusal_never_calls_the_agent(
    hass: HomeAssistant,
) -> None:
    """An impossible demo (press predates device-trigger capture) is not paired."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    at = datetime(2026, 12, 9, 17, 23, 21, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", "event.beehive_button_action", "", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture(
        "action", "input_boolean.beehive_occupied", "off", "on", at + timedelta(seconds=1)
    )
    # A live press watch knows this button (another kind), but no config
    # exists for this press: it predates device-trigger capture and cannot
    # be built as a device trigger.
    runtime.press_triggers = {
        ("event.beehive_button_action", "off"): {
            "platform": "device",
            "domain": "mqtt",
            "device_id": "beehive",
            "type": "action",
            "subtype": "off",
        }
    }
    try:
        agent = _ScriptedAgent(['{"pairing": {"p1": [0]}}'])
        with pytest.raises(AnalysisUnavailableError, match="predates device-trigger capture"):
            await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
        assert agent.calls == []
    finally:
        runtime.press_triggers = {}


async def test_recording_proposal_notes_only_demo_lands_the_model_action(
    hass: HomeAssistant,
) -> None:
    """A notes-only demonstration: the model's action arrives as enrichment
    and the staged config carries it — Create cannot die on empty actions."""
    entry = await setup_entry(hass, data={CONF_ENTITIES: [OFFICE, "switch.desk"]})
    # An OBSERVED entity (the whitelist's other source besides teaching):
    # subscribed AND present in the state machine.
    hass.states.async_set("switch.desk", "off")
    await hass.async_block_till_done()
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.notes = "turn the desk on"

    agent = _ScriptedAgent(
        [
            json.dumps(
                {"actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}]}
            )
        ]
    )
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert proposal["config"]["actions"] == [
        {"action": "switch.turn_on", "target": {"entity_id": "switch.desk"}}
    ]
    assert len(agent.calls) == 1
    assert "note" not in proposal


async def test_recording_proposal_notes_only_demo_fails_when_enrichment_is_refused(
    hass: HomeAssistant,
) -> None:
    """The no-sink rule protects a valid DEMONSTRATION, it is not a licence
    to park a broken proposal: a notes-only demo whose every enhancement is
    refused raises loudly and stages nothing Create could only refuse."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.notes = "do something nice"

    agent = _ScriptedAgent([json.dumps({"actions": [{"action": "no_such.turn_on"}]})])
    with pytest.raises(AnalysisUnavailableError) as excinfo:
        await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    assert "no usable action" in str(excinfo.value)
    assert len(agent.calls) == 2  # one repair, then the loud stop
    assert runtime.recording.proposal is None


async def test_recording_proposal_always_carries_every_demonstrated_action(
    hass: HomeAssistant,
) -> None:
    """Dropping a demonstrated action is STRUCTURALLY impossible now: the
    skeleton carries every recorded action and enrichment only appends. Two
    demonstrated actions, an enrichment that adds nothing → both replay."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    await _demo_handoff_session(hass, runtime, light=True)

    agent = _ScriptedAgent(['{"alias": "Both actions"}'])
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert len(agent.calls) == 1
    assert "switch.turn_on" in proposal["yaml"]
    assert "light.kitchen" in proposal["yaml"]  # not the model's trimmed-down idea


async def test_recording_proposal_refuses_an_invented_trigger_and_keeps_the_skeleton(
    hass: HomeAssistant,
) -> None:
    """A demonstrated entity still may not become a trigger it never was:
    reaching for `triggers` in the enrichment is refused (one repair), and if
    the model will not let go the staged config stays the plain skeleton."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    await _demo_handoff_session(hass, runtime)

    invented = json.dumps(
        {
            "triggers": [
                {"platform": "state", "entity_id": OFFICE, "to": "on"},
                {"platform": "state", "entity_id": "switch.desk"},
            ],
            "actions": [],
        }
    )
    agent = _ScriptedAgent([invented])
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert len(agent.calls) == 2  # one repair naming the refusal, then fallback
    # The invented switch.desk trigger never reaches the staged config…
    assert all(
        trigger.get("entity_id") != "switch.desk" for trigger in proposal["config"]["triggers"]
    )
    assert "enhancement was refused" in proposal["note"]
    # …and the repair note says why, plainly.
    assert "copied, not authored" in agent.calls[1][1]
    assert any("The enrichment was refused" in e["message"] for e in runtime.analysis_log)


async def test_recording_proposal_additions_pass_both_validators(
    hass: HomeAssistant,
) -> None:
    """Enrichment is not trusted because it is small: added actions must name
    a real service (HA validator preview) and a whitelisted entity, or the
    whole add-on is refused and the skeleton stages alone."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    await _demo_handoff_session(hass, runtime)

    bad_service = json.dumps(
        {"actions": [{"action": "no_such.turn_on", "target": {"entity_id": "switch.desk"}}]}
    )
    agent = _ScriptedAgent([bad_service])
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert len(agent.calls) == 2
    assert "enhancement was refused" in proposal["note"]
    assert "no_such.turn_on" not in proposal["yaml"]


async def test_author_learned_refuses_a_draft_with_the_wrong_trigger_order(
    hass: HomeAssistant,
) -> None:
    """OFFICE as trigger + KITCHEN as condition would fire on LEAVING the
    office, not on arriving in the kitchen — the reverse of the learned
    chain. Equivalence refuses it and the deterministic compile takes over."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.llm_available = True
    behaviour = _learned_candidate()
    runtime.behaviours[behaviour.id] = behaviour

    model_yaml = (
        "triggers:\n  - platform: state\n    entity_id: " + OFFICE + '\n    to: "off"\n'
        "conditions:\n  - condition: template\n    value_template: \"{{ states['"
        + KITCHEN
        + "'].state == 'on' }}\"\n"
        "actions:\n  - action: persistent_notification.create\n    data:\n      message: hi\n"
    )
    agent = FakeAgent(model_yaml)
    result = await analysis.async_author_learned(hass, entry, runtime, behaviour, agent_call=agent)
    assert result["authored_by"] == "deterministic (fallback)"
    assert len(agent.calls) == 2
    # The repair note says plainly that the compile's triggers are the contract.
    assert "copied from the demonstration" in agent.calls[1][1]
