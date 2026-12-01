"""Lifecycle regressions: unload, stop-flush, background tasks, recovery.

Split from test_integration.py (refactor 2.5): everything that exercises
what happens when an entry stops (or partially fails) — buffered writes
flushed, debounced saves serialised, the stopped runtime frozen, tracked
tasks cancelled, and registration recovering after a partial failure.

These use pytest-homeassistant-custom-component (dev-only).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.phil9000.const import (
    DOMAIN,
    OPTION_ANALYSIS_ENABLED,
)
from tests.helpers import (
    KITCHEN,
    OFFICE,
    flush_saves,
    native_env,
    set_state,
    setup_entry,
)


@pytest.fixture(autouse=True)
def auto_enable_custom(enable_custom_integrations):  # noqa: ANN001, ARG001
    """Enable custom_components loading for every test in this module."""


async def test_unload_flushes_buffered_events(hass: HomeAssistant) -> None:
    """F6 regression: presses buffered inside the 30s debounce window are
    flushed to disk on entry unload (which also runs on HA shutdown), not
    silently lost — and the pending timer is cancelled so it cannot fire
    against a runtime that is already being torn down."""
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.event_rows.append(
        {
            "entity_id": "button.demo_press",
            # relative time — ring rows must never embed a calendar date
            # (tests/test_static_guards.py); this row is only ever checked
            # for surviving the flush, never read through a now-window.
            "at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
            "old_state": None,
            "new_state": "press",
            "event": True,
        }
    )
    runtime.schedule_event_save(hass)
    assert runtime._event_save_pending is True
    assert runtime._event_save_cancel is not None

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert runtime._event_save_pending is False  # timer cancelled, not left pending

    from custom_components.phil9000.const import CONFIG_DIR, EVENT_RING_FILE
    from custom_components.phil9000.yaml_store import EventRingStore

    rows = EventRingStore(hass.config.path(CONFIG_DIR, EVENT_RING_FILE)).load()
    assert any(r["entity_id"] == "button.demo_press" for r in rows)


async def test_recording_saves_are_serialised(hass: HomeAssistant) -> None:
    """F3 regression: every capture fires its own save task and the LLM
    passes save too — without the recording lock two executor writes can
    interleave and an older snapshot can land last, losing the newest
    capture. The lock keeps saves one at a time."""
    import asyncio
    import threading
    import time

    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()

    guard = threading.Lock()
    state = {"current": 0, "highest": 0}

    def counting_save(session: object) -> None:  # noqa: ARG001 — fake store
        with guard:
            state["current"] += 1
            state["highest"] = max(state["highest"], state["current"])
        time.sleep(0.03)  # hold the "disk" so an unlocked pair would overlap
        with guard:
            state["current"] -= 1

    runtime.recording_store.save = counting_save  # type: ignore[method-assign]
    await asyncio.gather(*(runtime.async_persist_recording(hass) for _ in range(3)))
    assert state["highest"] == 1


async def test_events_during_the_unload_window_are_ignored(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F1 regression: HA unsubscribes an entry's bus listeners only
    AFTER async_unload_entry returns (_async_process_on_unload), so a press
    arriving in that window re-captured into the just-flushed session and
    re-armed the save debounce against the popped runtime. Calling the
    integration's unload directly leaves the listeners subscribed — exactly
    the window HA produces. (Config dir isolated per the shared-testing_config
    convention.)"""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    runtime.recording.set_mode("trigger")
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    assert [i.entity_id for i in runtime.recording.triggers] == [OFFICE]

    from custom_components.phil9000 import async_unload_entry

    await async_unload_entry(hass, entry)
    await hass.async_block_till_done()

    # The bus listeners are still live: in the real flow HA removes them in
    # the step that follows. They must now be inert.
    set_state(hass, KITCHEN, "on")
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()

    assert [i.entity_id for i in runtime.recording.triggers] == [OFFICE]
    assert runtime._recording_save_pending is False
    assert runtime._event_save_pending is False


async def test_capture_persists_are_debounced(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F1: every press spawned an untracked fire-and-forget persist
    task HA shutdown could drop mid-write; the event ring's pattern — one
    debounced flush while pressing, stop-flush on unload — now covers
    captures too."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    set_state(hass, OFFICE, "off")
    await hass.async_block_till_done()
    runtime.recording.set_mode("trigger")
    set_state(hass, OFFICE, "on")
    await hass.async_block_till_done()
    assert len(runtime.recording.triggers) == 1
    assert runtime._recording_save_pending is True  # one debounce, no task per press

    from custom_components.phil9000.const import CONFIG_DIR, RECORDING_FILE
    from custom_components.phil9000.yaml_store import RecordingStore

    recording_file = Path(hass.config.path(CONFIG_DIR, RECORDING_FILE))
    assert not recording_file.exists()  # a press writes nothing on its own

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert runtime._recording_save_pending is False  # unload cancelled the flush
    saved = RecordingStore(hass.config.path(CONFIG_DIR, RECORDING_FILE)).load()
    assert [i.entity_id for i in saved.triggers] == [OFFICE]  # …and wrote it itself


async def test_hit_counter_debounces_the_registry_write(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F8: every automation_triggered used to read-modify-write the
    whole native_automations.yaml — a chatty motion automation rewrote the
    registry file constantly. Counts bump in memory at once (the panel reads
    runtime rows) and hit the disk once, debounced."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    from custom_components.phil9000.models import NativeAutomationRecord

    runtime.native_automations.append(
        NativeAutomationRecord(id="nat-chatty", name="Chatty", source="learned")
    )
    # Map the automation entity to the row the same way Create does: the
    # registry entry's unique_id is the config item id.

    er.async_get(hass).async_get_or_create(
        "automation", "homeassistant", "nat-chatty", suggested_object_id="chatty"
    )
    native_file = Path(hass.config.path("phil9000", "native_automations.yaml"))

    for _ in range(3):  # a burst: motion three times in quick succession
        hass.bus.async_fire("automation_triggered", {"entity_id": "automation.chatty"})
    await hass.async_block_till_done()

    assert runtime.native_automations[0].hits == 3  # counted live
    assert not native_file.exists()  # not once per firing

    await flush_saves(hass)
    import yaml as yaml_mod

    rows = yaml_mod.safe_load(native_file.read_text(encoding="utf-8"))["automations"]
    assert next(r for r in rows if r["id"] == "nat-chatty")["hits"] == 3


async def test_commit_recording_persists_before_pushing(hass: HomeAssistant, tmp_path) -> None:
    """Review #4 F6: persist→push→snapshot was hand-written at six call
    sites; async_commit_recording owns the order now. Pinned contract: the
    disk already carries the change by the time subscribers receive the
    push, and the response snapshot matches."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    events: list[str] = []
    real_save = runtime.recording_store.save

    def spy_save(session: object) -> None:
        events.append("save")
        real_save(session)

    runtime.recording_store.save = spy_save  # type: ignore[method-assign]
    runtime.recording_subscribers.append(lambda _payload: events.append("push"))
    runtime.recording.notes = "ordered"

    snapshot = await runtime.async_commit_recording(hass)
    assert events == ["save", "push"]
    assert snapshot["notes"] == "ordered"


async def test_binary_lenient_store_files_never_block_setup(hass: HomeAssistant, tmp_path) -> None:
    """Review #6: UnicodeDecodeError escaped the lenient stores' catch, so a
    file saved as binary (a mangled copy is the classic) held the whole
    entry in NotReady — the opposite of "a damaged file is an empty
    store"."""
    native_env(hass, tmp_path)
    data_dir = Path(hass.config.path("phil9000"))
    data_dir.mkdir(parents=True)
    (data_dir / "analysis_log.yaml").write_bytes(b"\xff\xfebin")
    (data_dir / "events_ring.yaml").write_bytes(b"\x00\x01bin")
    entry = await setup_entry(hass)  # red pre-fix: setup does not complete
    from homeassistant.config_entries import ConfigEntryState

    assert entry.state is ConfigEntryState.LOADED


async def test_stopped_runtime_never_writes_after_the_stop_flush(
    hass: HomeAssistant, tmp_path
) -> None:
    """Review #6: task.cancel() cannot recall a coroutine past its last
    await — a late persist could land on top of the unload flush (or on
    top of what a reloaded entry writes). A stopped runtime is now
    write-frozen; only the stop-flush itself writes."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    assert await hass.config_entries.async_unload(entry.entry_id)

    # Anything still unwinding after the flush tries to save against the
    # popped runtime: it must be dropped, not dispatched.
    runtime.recording.notes = "scribbled after the stop flush"
    await runtime.async_persist_recording(hass)
    await runtime.async_persist_analysis_log(hass)
    text = Path(hass.config.path("phil9000", "recording.yaml")).read_text()
    assert "scribbled" not in text


async def test_unload_flush_writes_the_analysis_log(hass: HomeAssistant, tmp_path) -> None:
    """Review #8 F4: the stop-flush flushed events/recording/native/
    behaviours but not the analysis log, so lines written during the unload
    window (the busy-skip line, a run finishing in teardown) died with the
    runtime."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    log_path = Path(hass.config.path("phil9000", "analysis_log.yaml"))

    # A line written after setup, never otherwise persisted (writes happen
    # once per run, not per line).
    runtime.analysis_log.append(
        {"at": "2026-11-30T12:00:00+00:00", "level": "info", "message": "written in teardown"}
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert "written in teardown" in log_path.read_text()


async def test_analysis_log_persists_are_lock_serialised(hass: HomeAssistant, tmp_path) -> None:
    """Review #8 F4: every other store persists under its own lock; the
    analysis log had none, so a run's finally-persist could interleave with
    the busy-skip persist and land the older snapshot last — the torn-
    snapshot bug the store locks exist to stop."""
    native_env(hass, tmp_path)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]

    async with runtime._analysis_log_lock:  # red pre-fix: no such attribute
        task = hass.async_create_task(runtime.async_persist_analysis_log(hass))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()  # blocked behind the held lock
    await task
    assert task.exception() is None


async def test_ui_registration_recovers_after_a_partial_failure(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Review #5 F10: static-path and panel registration shared one try — if
    the panel step threw AFTER the path landed, nothing recorded that the
    path was registered, so every retry re-registered it, HA rejected the
    duplicate, and the sidebar panel never appeared without a full restart."""
    from homeassistant.components import panel_custom

    from custom_components.phil9000 import _async_ensure_ui

    calls = {"static": 0, "panel": 0}

    class FakeHttp:
        async def async_register_static_paths(self, configs: object) -> bool:
            calls["static"] += 1
            if calls["static"] > 1:
                raise RuntimeError("duplicate static path")  # HA's real response
            return True

    async def broken_panel(_hass: object, **_kwargs: object) -> None:
        calls["panel"] += 1
        raise RuntimeError("frontend hiccup")

    hass.config.components.add("http")
    hass.config.components.add("frontend")
    monkeypatch.setattr(hass, "http", FakeHttp(), raising=False)
    monkeypatch.setattr(panel_custom, "async_register_panel", broken_panel)

    assert await _async_ensure_ui(hass) is False
    assert calls == {"static": 1, "panel": 1}

    async def working_panel(_hass: object, **_kwargs: object) -> None:
        calls["panel"] += 1

    monkeypatch.setattr(panel_custom, "async_register_panel", working_panel)
    assert await _async_ensure_ui(hass) is True
    assert calls == {"static": 1, "panel": 2}  # the path was NOT re-registered


async def test_unload_cancels_background_tasks_before_flushing(
    hass: HomeAssistant, tmp_path, monkeypatch
) -> None:
    """Review #5 F2: the conversion and nightly tasks were fire-and-forget —
    they outlived the entry, kept persisting against the popped runtime and
    could land writes AFTER async_unload_entry's stop-flush. Background tasks
    are tracked on the runtime now, and the unload cancels them first."""
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.phil9000 import analysis as analysis_module

    native_env(hass, tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    landed = {"tail": 0}

    async def slow_nightly(
        _hass: HomeAssistant, _entry: object, _runtime: object, **_: object
    ) -> None:
        started.set()
        await release.wait()
        landed["tail"] += 1  # stand-in for the nightly's persist tail

    monkeypatch.setattr(analysis_module, "async_run_analysis", slow_nightly)
    entry = await setup_entry(hass, options={OPTION_ANALYSIS_ENABLED: True})
    runtime = hass.data[DOMAIN][entry.entry_id]

    async_fire_time_changed(hass, dt_util.now() + timedelta(days=2))
    # NO async_block_till_done here: the nightly task is deliberately
    # unfinished (that is the scenario) and the hass harness waits for it.
    await asyncio.wait_for(started.wait(), timeout=2)
    assert runtime.background_tasks  # the running nightly is tracked

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not runtime.background_tasks
    release.set()
    for _ in range(20):
        await asyncio.sleep(0.02)
        if landed["tail"]:
            break
    assert landed["tail"] == 0  # the cancelled run never reached its persist tail


async def test_unload_persists_the_recording_session(hass: HomeAssistant, tmp_path) -> None:
    """F8 regression: sensor captures persist via untracked fire-and-forget
    tasks, so unload (which also runs on HA shutdown) must flush the session
    itself — a crash or restart must not lose what the user demonstrated.

    Config dir goes to tmp_path (see the event-feed test note): the armed
    session this test leaves behind must not leak into other tests through
    the shared default testing_config dir.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime.recording.clear()
    runtime.recording.set_mode("trigger")
    runtime.recording.capture(
        "trigger", OFFICE, "off", "on", datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
    )
    # Deliberately NOT running any save task first: only the unload flush
    # can get this capture to disk.

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.phil9000.const import CONFIG_DIR, RECORDING_FILE
    from custom_components.phil9000.yaml_store import RecordingStore

    saved = RecordingStore(hass.config.path(CONFIG_DIR, RECORDING_FILE)).load()
    assert [i.entity_id for i in saved.triggers] == [OFFICE]


async def test_recording_push_carries_the_request_snapshot_exactly(
    hass: HomeAssistant, tmp_path
) -> None:
    """F3 regression: the live push used to skip proposal_revises while
    record_status included it — two tabs could disagree about one card after
    a refine staged a revision of a live automation. One builder now backs
    both paths. (Config dir isolated: the parked proposal below must not
    leak through the unload flush into other tests.)"""
    from custom_components.phil9000.models import NativeAutomationRecord

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(config_dir)
    entry = await setup_entry(hass)
    runtime = hass.data[DOMAIN][entry.entry_id]
    await runtime.async_upsert_native(
        hass,
        NativeAutomationRecord(
            id="nat-push1", name="TV pause light", source="recorded", demo={"entities": [OFFICE]}
        ),
    )
    runtime.recording.proposal = {"native": True, "automation_id": "nat-push1"}
    runtime.recording.proposal_id = "nat-push1"

    received: list[dict] = []
    runtime.recording_subscribers.append(received.append)
    runtime.push_recording()

    assert received[0]["proposal_revises"] == "TV pause light"
    assert received == [runtime.recording_snapshot()]
