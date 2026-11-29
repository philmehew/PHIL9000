"""HA-harness tests for the analyser plumbing (Milestone 5), mocked end to end.

The recorder read and the conversation agent are injected, so these tests
are deterministic: fake history in, fake LLM JSON out, validated candidates
on disk.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import ServiceValidationError

from custom_components.phil9000.analyser import LLM_JSON_OUTPUT_RULE
from custom_components.phil9000.analysis import (
    AnalysisUnavailableError,
    async_run_analysis,
    async_run_behaviour_refine,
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
from custom_components.phil9000.models import BehaviourStatus
from custom_components.phil9000.seed import end_of_work_day
from tests.helpers import (
    KITCHEN,
    OFFICE,
    capture_calls,
    native_env,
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
    assert refined.occurrences == 2  # the engine's tally is untouched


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

    monkeypatch.setattr(analysis, "_async_call_ai_task_agent", fake_ai_task)
    reply = await analysis.async_call_agent(hass, "ai_task.strix_halo", "PROMPT")
    assert calls == [("ai_task.strix_halo", "PROMPT")]
    result = analysis.parse_analysis_reply(reply, existing=[])
    assert [b.name for b in result.new] == ["Evening handoff"]


async def test_ai_task_agent_error_maps_to_unavailable(hass: HomeAssistant, monkeypatch) -> None:
    from custom_components.phil9000 import analysis

    async def failing(hass, agent_id, prompt):  # noqa: ANN001, ARG001
        raise analysis.AnalysisUnavailableError("AI task agent call failed: boom")

    monkeypatch.setattr(analysis, "_async_call_ai_task_agent", failing)
    with pytest.raises(AnalysisUnavailableError, match="boom"):
        await analysis.async_call_agent(hass, "ai_task.strix_halo", "PROMPT")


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
    monkeypatch.setattr("custom_components.phil9000.analysis.AGENT_TIMEOUT_SECONDS", 0.05)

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
    # A candidate (not confirmed): a confirmed row would trigger the Phase 4
    # conversion pass on every setup, and its log lines are tested in
    # tests/test_conversion.py.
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
                "at": "2026-11-23T22:00:00+00:00",
                "old_state": None,
                "new_state": "toggle",
                "event": True,
            },
            # Muted after capture: must not leak into the digest.
            {
                "entity_id": "event.muted_cam_motion",
                "at": "2026-11-23T22:05:00+00:00",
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
            "at": "2026-11-23T22:00:00+00:00",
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


async def test_recording_proposal_stages_a_native_automation(hass: HomeAssistant) -> None:
    """Propose → a staged NATIVE automation: nothing enters the engine and
    nothing is written to HA — Create is the only door."""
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

    agent = FakeAgent(NATIVE_YAML)
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert proposal["native"] is True
    assert proposal["name"] == "Evening handoff"  # from the YAML's alias
    assert runtime.recording.proposal_id == proposal["automation_id"]
    assert str(runtime.recording.proposal_id).startswith("rec-")
    assert any(OFFICE in line for line in proposal["summary"])
    assert "triggers:" in proposal["yaml"]
    # HA will run it — nothing engine-side, no rec- rows pile up.
    assert not [bid for bid in runtime.engine.behaviours if bid.startswith("rec-")]

    messages = [e["message"] for e in runtime.analysis_log]
    assert any(m.startswith("Sending the demonstration") for m in messages)
    assert any(m.startswith("Recording proposal started") for m in messages)
    assert any(m.startswith("Recording proposal finished") for m in messages)

    # A refinement rewrites the SAME staged proposal: no piling up.
    proposal_id = runtime.recording.proposal_id
    await async_run_recording_pass(hass, entry, runtime, message="only weekdays", agent_call=agent)
    assert runtime.recording.proposal_id == proposal_id
    assert "only weekdays" in agent.calls[-1][1]  # the wording reached the model
    assert not [bid for bid in runtime.engine.behaviours if bid.startswith("rec-")]


# -- the AI master switch -----------------------------------------------------


async def test_recording_propose_retries_when_the_reply_is_not_yaml(
    hass: HomeAssistant,
) -> None:
    """A prose reply (HA's ai_task persona makes small models analyze instead
    of emitting YAML) gets one reformat retry that re-sends the FULL original
    instructions with the failure stated — a truncated YAML tail can be
    re-derived that way, unlike a bare "fix this text" prompt."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    capture_calls(hass, "switch", "turn_on")
    at = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    runtime.recording.set_mode("trigger")
    runtime.recording.capture("trigger", OFFICE, "off", "on", at)
    runtime.recording.set_mode("action")
    runtime.recording.capture("action", "switch.desk", "off", "on", at)

    class TwoStepAgent:
        """First call babbles like a reasoning model, second returns YAML."""

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def __call__(self, hass, agent_id, prompt):  # noqa: ANN001
            self.calls.append(prompt)
            return (
                "Let me analyze the demonstration carefully.\n\n**Triggers recorded:** 1. …"
                if len(self.calls) == 1
                else NATIVE_YAML
            )

    agent = TwoStepAgent()
    proposal = await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    await hass.async_block_till_done()

    assert proposal["name"] == "Evening handoff"
    assert len(agent.calls) == 2
    # The retry carries the failure note AND the full original instructions.
    assert "not valid automation YAML" in agent.calls[1]
    assert "Recorded TRIGGERS" in agent.calls[1]
    # The recovery is visible in the analysis log, not silent.
    messages = [e["message"] for e in runtime.analysis_log]
    assert any("The reply was not automation YAML — asking again" in m for m in messages)


async def test_recording_propose_two_bad_replies_fail_with_evidence(
    hass: HomeAssistant,
) -> None:
    """When even the reformat retry is prose, the run fails loudly with the
    second reply's head as the diagnostic evidence."""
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
    with pytest.raises(AnalysisUnavailableError) as excinfo:
        await async_run_recording_pass(hass, entry, runtime, agent_call=agent)
    assert "not automation YAML" in str(excinfo.value)
    assert "I'm not sure what you demonstrated" in str(excinfo.value)
    assert len(agent.calls) == 2  # first reply + reformat retry, then give up


# -- refining created recorded automations ---------------------------------------


def _seed_confirmed_recording(runtime, behaviour_id: str = "rec-refine01") -> str:
    """Add a confirmed recorded automation straight to the engine."""
    from custom_components.phil9000.recording import proposal_to_behaviour

    behaviour = proposal_to_behaviour(
        {
            "name": "Front Room TV Pause Light",
            "description": "Light follows the TV.",
            "steps": [
                {"entity_id": OFFICE, "to_state": "on", "max_gap_seconds": 300},
                {"entity_id": KITCHEN, "to_state": "off", "max_gap_seconds": 600},
            ],
            "actions": [{"domain": "switch", "service": "turn_on", "entity_id": "switch.desk"}],
            "weekdays": [1, 2, 3, 4, 5],
            "cooldown_seconds": 3600,
        },
        behaviour_id=behaviour_id,
    )
    runtime.engine.add_behaviour(behaviour)
    return behaviour_id


async def test_refine_existing_recorded_automation(hass: HomeAssistant) -> None:
    """Refine sends the behaviour's own definition and STAGES the revision:
    the live automation is untouched until Create applies it."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()  # shared config dir: start with an idle session
    behaviour_id = _seed_confirmed_recording(runtime)

    agent = FakeAgent(
        json.dumps(
            {
                "name": "Front Room TV Pause Light",
                "description": "Light follows the TV on workday evenings.",
                "steps": [
                    {"entity_id": OFFICE, "to_state": "on", "max_gap_seconds": 900},
                    {"entity_id": KITCHEN, "to_state": "off", "max_gap_seconds": 600},
                ],
                "actions": [
                    {"domain": "switch", "service": "turn_off", "entity_id": "switch.desk"}
                ],
                "weekdays": [5],
                "cooldown_seconds": 600,
                "reply": "Now Fridays only, and the desk switches off.",
            }
        )
    )
    reply = await async_run_behaviour_refine(
        hass, entry, runtime, behaviour_id, "friday evenings, desk off instead", agent_call=agent
    )
    await hass.async_block_till_done()

    assert reply == "Now Fridays only, and the desk switches off."
    # Nothing applied: the live automation keeps running its definition.
    live = runtime.engine.behaviours[behaviour_id]
    assert live.status is BehaviourStatus.CONFIRMED
    assert live.weekdays == {1, 2, 3, 4, 5}
    assert live.steps[0].max_gap_seconds == 300
    assert live.actions[0].service == "turn_on"
    # …and the revision is parked on the session for the recording card.
    assert runtime.recording.proposal_id == behaviour_id
    assert runtime.recording.proposal is not None
    assert runtime.recording.proposal["weekdays"] == [5]
    assert runtime.recording.proposal["steps"][0]["max_gap_seconds"] == 900
    assert runtime.recording.proposal["actions"][0]["service"] == "turn_off"
    # The prompt carried the definition (not the gone demonstration).
    assert "Light follows the TV." in agent.calls[0][1]
    assert "friday evenings, desk off instead" in agent.calls[0][1]
    messages = [e["message"] for e in runtime.analysis_log]
    assert any(m.startswith("Refining recorded automation") for m in messages)
    assert any("staged for Create" in m for m in messages)
    # The terminal entry carries the post-event state: the panel's live
    # status (the Analysis running banner) must not stick after a refine.
    assert runtime.analysis_log[-1]["running"] is False


async def test_refine_wont_clobber_the_session(hass: HomeAssistant) -> None:
    """Refining a second automation while the card holds work (a parked
    revision) refuses — Create or Discard the first one first."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()  # shared config dir: start with an idle session
    first = _seed_confirmed_recording(runtime, "rec-first01")
    second = _seed_confirmed_recording(runtime, "rec-second2")

    agent = FakeAgent(
        json.dumps(
            {
                "name": "Front Room TV Pause Light",
                "description": "Light follows the TV.",
                "steps": [{"entity_id": OFFICE, "to_state": "on", "max_gap_seconds": 300}],
                "actions": [{"domain": "switch", "service": "turn_on", "entity_id": "switch.desk"}],
                "weekdays": [1, 2, 3, 4, 5],
                "cooldown_seconds": 3600,
                "reply": "ok",
            }
        )
    )
    await async_run_behaviour_refine(hass, entry, runtime, first, "change it", agent_call=agent)
    with pytest.raises(AnalysisUnavailableError, match="recording card already holds work"):
        await async_run_behaviour_refine(
            hass, entry, runtime, second, "change it", agent_call=agent
        )
    # Re-refining the SAME automation is allowed (it overwrites the parking).
    await async_run_behaviour_refine(
        hass, entry, runtime, first, "change it more", agent_call=agent
    )


async def test_refine_existing_recorded_automation_fails_safely(
    hass: HomeAssistant,
) -> None:
    """Empty wording, unknown ids and non-recorded ids refuse before an agent
    call; a stray-entity revision fails loudly instead of being applied."""
    seed_behaviours(hass, end_of_work_day())
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()  # shared config dir: start with an idle session
    behaviour_id = _seed_confirmed_recording(runtime)
    agent = FakeAgent()

    with pytest.raises(AnalysisUnavailableError, match="type what to change"):
        await async_run_behaviour_refine(
            hass, entry, runtime, behaviour_id, "   ", agent_call=agent
        )
    with pytest.raises(AnalysisUnavailableError, match="no behaviour rec-missing"):
        await async_run_behaviour_refine(
            hass, entry, runtime, "rec-missing", "change it", agent_call=agent
        )
    # end_of_work_day is a hand-seeded (non rec-) behaviour.
    with pytest.raises(AnalysisUnavailableError, match="only recorded automations"):
        await async_run_behaviour_refine(
            hass, entry, runtime, "end_of_work_day", "change it", agent_call=agent
        )
    # The reply must keep at least one existing step entity.
    agent.reply = json.dumps(
        {
            "name": "Stray",
            "steps": [{"entity_id": "media_player.stray", "to_state": "on"}],
            "actions": [],
        }
    )
    with pytest.raises(AnalysisUnavailableError, match="kept none of the existing steps"):
        await async_run_behaviour_refine(
            hass, entry, runtime, behaviour_id, "change it", agent_call=agent
        )
    # The guardrail refusals stayed local; only the final attempt reached the
    # model, and its outcome failed loudly instead of being applied.
    assert len(agent.calls) == 1
    assert runtime.engine.behaviours[behaviour_id].actions[0].service == "turn_on"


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
