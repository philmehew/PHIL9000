"""PHIL9000 — learns household behaviour from Home Assistant sensor data.

The pure domain logic (models, YAML store, pattern compiler) lives in this
package with **no Home Assistant imports**: every ``homeassistant.*`` import
here is function-local so the core modules stay importable and testable
without Home Assistant installed. ``tests/test_purity.py`` guards this
boundary. This module is the thin adapter over the event bus, services and
storage. Since Phase 4 it does *no* behaviour detection or execution: live
events only feed the activity feed, the event ring and the teaching
session. Automations PHIL9000 created run in Home Assistant itself; the
engine object survives only as the container for candidate and dismissed
rows (deleted in Phase 5).
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from . import analysis, conversion, learned, websocket_api
from .activity import is_feed_noise
from .const import (
    ANALYSIS_LOG_FILE,
    ATTR_BEHAVIOUR_ID,
    BEHAVIOURS_FILE,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONFIG_DIR,
    DOMAIN,
    EVENT_RING_FILE,
    EVENT_RING_LIMIT,
    NATIVE_AUTOMATIONS_FILE,
    NIGHTLY_HOUR,
    NIGHTLY_MINUTE,
    NOT_LOADED,
    OPTION_ANALYSIS_ENABLED,
    PANEL_URL_PATH,
    PANEL_WEBCOMPONENT,
    RECORDING_FILE,
    SAVE_DEBOUNCE_SECONDS,
    SERVICE_CONFIRM_BEHAVIOUR,
    SERVICE_DISMISS_BEHAVIOUR,
    SERVICE_RUN_ANALYSIS,
    STATIC_URL_PATH,
    UI_REGISTERED_FLAG,
    UI_STATIC_FLAG,
    VERSION,
)
from .engine import BehaviourRegistry
from .models import (
    Behaviour,
    BehaviourAction,
    BehaviourStatus,
    BehaviourStep,
    NativeAutomationRecord,
    Observation,
)
from .recording import RecordingSession, is_actionable_capture
from .subscriptions import Subscriptions, registry_is_noise
from .yaml_store import (
    AnalysisLogStore,
    BehaviourStore,
    EventRingStore,
    NativeAutomationStore,
    RecordingStore,
)

__all__ = [
    "Behaviour",
    "BehaviourAction",
    "BehaviourStatus",
    "BehaviourStep",
    "BehaviourRegistry",
    "Observation",
    "BehaviourStore",
]

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Event, HomeAssistant, ServiceCall

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class Phil9000Runtime:
    """Per-config-entry runtime state, stored in hass.data[DOMAIN]."""

    # The loaded rows (candidates + dismissed memory + any legacy row awaiting
    # conversion). Phase 4 retired the detector; the live matcher now lives in
    # ``support`` as a history checker, so this is a plain row container.
    engine: BehaviourRegistry
    store: BehaviourStore
    subscriptions: Subscriptions
    is_noise: Callable[[str], bool]
    # Snapshot of entry.options at setup/reload; the update listener only
    # reloads when options actually change (entity selection swaps in place).
    options_snapshot: dict = field(default_factory=dict)
    # Panel subscribers for the live activity feed: callbacks taking one
    # feed row (see activity.py) and never raising.
    activity_subscribers: list[Callable[[dict], None]] = field(default_factory=list)
    # True while an LLM analysis pass is running (one run at a time).
    analysis_running: bool = False
    # Ring buffer of recent analysis runs (oldest first), entries
    # {"at": iso-utc, "level": "info"|"error", "message": str}: what the
    # analyser did and what came back, shown in the panel's Analysis log.
    analysis_log: list[dict] = field(default_factory=list)
    analysis_log_store: AnalysisLogStore | None = None
    # Panel subscribers for the live analysis log (same contract as above).
    analysis_log_subscribers: list[Callable[[dict], None]] = field(default_factory=list)
    # The teaching-in-progress session (see recording.py): captured triggers
    # and actions, notes, and the LLM's proposal, edited in the panel.
    recording: RecordingSession = field(default_factory=RecordingSession)
    recording_store: RecordingStore | None = None
    # Panel subscribers for the live recording session (same contract: one
    # full session snapshot per change, callbacks never raising).
    recording_subscribers: list[Callable[[dict], None]] = field(default_factory=list)
    # Registry of automations PHIL9000 created natively in HA
    # (docs/native-automations-migration.md): the panel's "description and
    # shortcut" rows. HA owns the runtime; this is PHIL9000's record.
    native_automations: list[NativeAutomationRecord] = field(default_factory=list)
    native_store: NativeAutomationStore | None = None
    # Rolling buffer of event-entity firings (buttons, remotes): rows like
    # {"entity_id", "at", "old_state": None, "new_state": <event type>,
    # "event": True}, oldest first. Events are not state changes, so the
    # states recorder never holds them — this ring is the history the feed,
    # detection evidence and the LLM digest read.
    event_rows: list[dict] = field(default_factory=list)
    event_store: EventRingStore | None = None
    # Background tasks this entry started (legacy conversion, nightly
    # analysis). Review #5 F2: fire-and-forget tasks outlived the entry —
    # a nightly mid-run kept persisting against the popped runtime and
    # could land its write after the unload stop-flush, the data-loss
    # window. Tracked here so async_unload_entry cancels them FIRST.
    background_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    _event_save_pending: bool = False
    _recording_save_pending: bool = False
    _hits_save_pending: bool = False
    # Serialise each file's writes. Several coroutines persist the same store
    # (the nightly analysis, panel edits, the hit counter, recording passes);
    # without a lock an older in-memory snapshot can land after a newer one and
    # silently revert a mutation.
    _save_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _native_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _recording_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # The analysis log's own write lock (review #8 F4): a run's
    # finally-persist can otherwise interleave with the busy-skip persist
    # in async_run_analysis and land the older snapshot last — the exact
    # torn-snapshot bug the other store locks exist to stop.
    _analysis_log_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Serialise the recording-session MUTATORS that cross awaits: Create
    # (handle_record_save) reads the session, then awaits the validator, the
    # item lookup and the HA commit before clearing it — without this a
    # record_mode/record_refine on another connection could flip mode or
    # stage a proposal into the session Create is about to clear (losing it).
    # LLM passes do NOT hold it across the model turn; they take it only to
    # stage, after re-checking session.changes (see RecordingSession).
    _recording_cmd_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # The debounce timers' cancel handles: kept so entry unload can cancel a
    # pending flush and run it itself, rather than have it fire against a
    # runtime that is already being torn down.
    _event_save_cancel: Callable[[], None] | None = field(default=None, repr=False)
    _recording_save_cancel: Callable[[], None] | None = field(default=None, repr=False)
    _hits_save_cancel: Callable[[], None] | None = field(default=None, repr=False)
    # Set at the top of entry unload: HA unsubscribes the entry's bus
    # listeners only AFTER async_unload_entry returns (config_entries
    # ._async_process_on_unload), so events still fire against us during the
    # unload window. Handlers must not mutate state the unload has just
    # flushed or re-arm save debounces against a popped runtime.
    stopped: bool = False
    # True ONLY while async_unload_entry's own stop-flush runs: a stopped
    # runtime writes nothing else, ever (see _async_guarded_save).
    unload_flushing: bool = False
    # Whether the household has an LLM route for proposals (configured
    # agent, or an agent integration present). Drives the panel's
    # simplified no-LLM record flow. Recomputed on setup, entry data
    # changes, and every record_status.
    llm_available: bool = True

    # -- mutations shared by services and the websocket API --------------

    async def _async_guarded_save(
        self, hass: HomeAssistant, save: Callable[[Any], None], rows: Any, filename: str
    ) -> None:
        """The one persistence policy: an executor save that never raises.

        A save can fail on OSError (disk, permissions) but also on
        ``yaml.YAMLError``/TypeError from ``safe_dump`` (a poisoned dict).
        Either way the caller survives — logged, never raised — because the
        same files are rewritten by the next mutation. Callers hold their
        store's lock around this.

        Review #6: task.cancel() cannot recall a coroutine that already
        passed its last await, and executor jobs outlive the entry — so a
        save dispatched by a dying task could still land on top of what a
        reloaded entry writes. A stopped runtime is write-frozen; only the
        unload stop-flush itself (unload_flushing) gets through.
        """
        if self.stopped and not self.unload_flushing:
            _LOGGER.debug("PHIL9000 ignored a post-unload save of %s", filename)
            return
        try:
            await hass.async_add_executor_job(save, rows)
        except Exception:  # noqa: BLE001 — persistence must not take the loop down
            _LOGGER.warning("PHIL9000 could not persist %s", filename, exc_info=True)

    def require_behaviour(self, behaviour_id: str) -> Behaviour:
        behaviour = self.engine.behaviours.get(behaviour_id)
        if behaviour is None:
            raise ValueError(f"unknown behaviour id {behaviour_id!r}")
        return behaviour

    async def async_persist_behaviours(self, hass: HomeAssistant) -> None:
        """Persist behaviours.yaml under the save lock.

        The snapshot is taken *inside* the lock so the last writer always holds
        the latest in-memory state; overlapping saves can no longer write an
        older snapshot last. Persistence must never take the loop down
        (shared policy: _async_guarded_save).
        """
        async with self._save_lock:
            await self._async_guarded_save(
                hass,
                self.store.save,
                list(self.engine.behaviours.values()),
                "behaviours.yaml",
            )

    async def async_persist_analysis_log(self, hass: HomeAssistant) -> None:
        """Write the analysis log file under its own lock; a log write must
        never sink a run (shared guarded-save policy: _async_guarded_save).
        The lock is what keeps two overlapping persists (run finally +
        busy-skip) from landing the older snapshot last (review #8 F4)."""
        if self.analysis_log_store is None:
            return
        async with self._analysis_log_lock:
            await self._async_guarded_save(
                hass, self.analysis_log_store.save, list(self.analysis_log), "the analysis log"
            )

    async def async_persist_native(self, hass: HomeAssistant) -> None:
        """Persist native_automations.yaml under the native lock."""
        if self.native_store is None:
            return
        async with self._native_lock:
            await self._async_guarded_save(
                hass,
                self.native_store.save,
                list(self.native_automations),
                "native_automations.yaml",
            )

    async def async_confirm_to_native(
        self, hass: HomeAssistant, behaviour_id: str, name: str | None = None
    ) -> NativeAutomationRecord:
        """Confirm a candidate by CREATING its native automation (Phase 3).

        The single gate both the panel's Create button and the confirm
        service go through: compile → validate → write in HA (learned.py).
        The engine row is removed by the create path; a demonstration
        session holding this proposal completes and clears, exactly as an
        old-style confirmation used to.
        """
        behaviour = self.require_behaviour(behaviour_id)
        record = await learned.async_create_from_behaviour(hass, self, behaviour, name=name)
        async with self.recording_command():
            if behaviour_id == self.recording.proposal_id and self.recording.mode is not None:
                self.recording.clear()
                await self.async_commit_recording(hass)
        return record

    async def async_set_status(
        self, hass: HomeAssistant, behaviour_id: str, status: BehaviourStatus
    ) -> Behaviour:
        """Set a behaviour's status (idempotent) and persist immediately.

        Since Phase 4 confirmation always means "create the Home Assistant
        automation" (the engine runs nothing): a CANDIDATE goes through the
        create gate, and a legacy CONFIRMED row — one the startup conversion
        could not take — retries through the same gate. A dismissed pattern
        refuses confirmation: the nightly no longer learns it. Dismiss stays
        available for any row.
        """
        behaviour = self.require_behaviour(behaviour_id)
        if status is BehaviourStatus.CONFIRMED:
            if behaviour.status is BehaviourStatus.DISMISSED:
                raise learned.LearnedCreateError(
                    f"{behaviour.name!r} was dismissed — the nightly no longer "
                    "learns it, and there is nothing to create"
                )
            await self.async_confirm_to_native(hass, behaviour_id)
            return behaviour
        if behaviour.status is not status:
            behaviour.status = status
            await _async_save(hass, self)
        return behaviour

    async def async_rename(self, hass: HomeAssistant, behaviour_id: str, name: str) -> Behaviour:
        """Give a behaviour the user's own name; LLM refinements then keep it."""
        behaviour = self.require_behaviour(behaviour_id)
        behaviour.name = name
        behaviour.custom_name = True
        await _async_save(hass, self)
        return behaviour

    async def async_persist_recording(self, hass: HomeAssistant) -> None:
        """Write recording.yaml; a session save must never break the caller.

        Under the recording lock: the debounced capture flush, the LLM
        passes and the panel commands all save too, so without serialising,
        two executor writes can interleave and an older snapshot land last —
        losing the newest capture (the user's effort). Same reason behaviours
        and native rows have their locks.
        """
        if self.recording_store is None:
            return
        async with self._recording_lock:
            await self._async_guarded_save(
                hass, self.recording_store.save, self.recording, "recording.yaml"
            )

    async def async_commit_recording(self, hass: HomeAssistant) -> dict[str, Any]:
        """The one ordered tail of every recording command: persist, push,
        then hand back the snapshot for the response. Persisting BEFORE the
        push means a panel tab receiving the push can never see state the
        disk does not have; one method so the order cannot drift between
        callers."""
        await self.async_persist_recording(hass)
        self.push_recording()
        return self.recording_snapshot()

    async def async_upsert_native(
        self, hass: HomeAssistant, record: NativeAutomationRecord
    ) -> list[NativeAutomationRecord]:
        """Insert/replace one native-automation registry row and save.

        The read-modify-write and the persist run under the native lock so the
        hit counter racing a panel edit (or the nightly feedback pass) cannot
        write an older registry snapshot last.
        """
        async with self._native_lock:
            self.native_automations = [r for r in self.native_automations if r.id != record.id]
            self.native_automations.append(record)
            if self.native_store is not None:
                await self._async_guarded_save(
                    hass,
                    self.native_store.save,
                    list(self.native_automations),
                    "native_automations.yaml",
                )
            return list(self.native_automations)

    async def async_remove_native(
        self, hass: HomeAssistant, automation_id: str
    ) -> list[NativeAutomationRecord]:
        """Drop one native-automation registry row and save."""
        async with self._native_lock:
            self.native_automations = [r for r in self.native_automations if r.id != automation_id]
            if self.native_store is not None:
                await self._async_guarded_save(
                    hass,
                    self.native_store.save,
                    list(self.native_automations),
                    "native_automations.yaml",
                )
            return list(self.native_automations)

    def observed_entities(self, hass: HomeAssistant) -> list[str]:
        """Concrete entities currently observed (whole-domain specs expanded).

        The one definition of "observed": authoring whitelists, panel feeds
        and setup logging all read through here.
        """
        return self.subscriptions.expand(hass.states.async_entity_ids(), self.is_noise)

    def recording_snapshot(self) -> dict[str, Any]:
        """The recording card payload: session + llm_available + revises line.

        The ONE snapshot builder, shared by the live push (push_recording)
        and the record_status request, so a panel tab receiving the push and
        one re-fetching can never disagree about the same card. Every
        recording response must carry llm_available: the panel replaces its
        whole snapshot with the payload, and a missing flag flips the card to
        the simplified no-LLM variant — the bug that made the notes box
        vanish when deleting a capture. When the pending proposal is a parked
        revision of a LIVE automation the card must say so: Create applies it
        to that automation; until then the automation runs unchanged.
        """
        snapshot = self.recording.to_dict()
        snapshot["llm_available"] = self.llm_available
        proposal_id = self.recording.proposal_id or ""
        target = self.engine.behaviours.get(proposal_id)
        if target is not None and target.status is not BehaviourStatus.CANDIDATE:
            snapshot["proposal_revises"] = target.name
        native = next((r for r in self.native_automations if r.id == proposal_id), None)
        if native is not None:
            snapshot["proposal_revises"] = native.name
        return snapshot

    def push_recording(self) -> None:
        """Push the current session snapshot to every recording subscriber."""
        payload = self.recording_snapshot()
        for subscriber in list(self.recording_subscribers):
            try:
                subscriber(payload)
            except Exception:  # noqa: BLE001 — a stale connection must not break capture
                _LOGGER.debug("PHIL9000 recording subscriber failed", exc_info=True)

    @asynccontextmanager
    async def recording_command(self) -> AsyncIterator[None]:
        """Serialize recording-session commands (see _recording_cmd_lock).

        Held by the websocket mutators (mode/remove/notes/clear/Create) for
        their whole read-modify-write tail, and by the LLM passes for
        STAGING ONLY — never across the model turn.

        Lock ordering (review #8 F3): this lock is the OUTERMOST one. Its
        Create tail holds the commit helpers, which take the store locks
        beneath it — _writer_lock and _native_lock via
        async_commit_automation, then _save_lock and _recording_lock via
        the persist/commit calls. Nothing may take this lock while holding
        any store lock; async_confirm_to_native, for instance, runs it
        before, never inside, the native lock, so the graph stays acyclic.
        The earlier claim that only recording.yaml's own write lock sits
        below this one was false — the ordering above is the real
        invariant protecting future refactors.
        """
        async with self._recording_cmd_lock:
            yield

    def schedule_event_save(self, hass: HomeAssistant) -> None:
        """Persist the event ring soon, collapsed: button runs arrive in bursts."""
        if self._event_save_pending:
            return
        self._event_save_pending = True
        from homeassistant.helpers.event import (  # function-local: purity guard
            async_call_later,
        )

        async def _flush(now: datetime) -> None:  # noqa: ARG001
            self._event_save_pending = False
            self._event_save_cancel = None
            await self.async_flush_events(hass)

        # Keep the cancel handle so unload can stop this firing against a
        # runtime that is already being torn down (and flush it itself).
        self._event_save_cancel = async_call_later(hass, SAVE_DEBOUNCE_SECONDS, _flush)

    async def async_flush_events(self, hass: HomeAssistant) -> None:
        """Persist the event ring now (the debounce timer's target; the
        unload stop-flush calls it directly)."""
        if self.event_store is None:
            return
        await self._async_guarded_save(
            hass, self.event_store.save, list(self.event_rows), "the events ring"
        )

    def cancel_event_save(self) -> None:
        """Stop any pending debounce flush (called on entry unload)."""
        if self._event_save_cancel is not None:
            self._event_save_cancel()
            self._event_save_cancel = None
        self._event_save_pending = False

    def schedule_recording_save(self, hass: HomeAssistant) -> None:
        """Persist the recording session soon, collapsed.

        A demonstration is a burst of presses; the same debounce the event
        ring uses keeps each press from spawning its own untracked save
        task, and the unload flush (async_unload_entry) is the stop-flush,
        so nothing outstanding dies with the loop.
        """
        if self._recording_save_pending:
            return
        self._recording_save_pending = True
        from homeassistant.helpers.event import (  # function-local: purity guard
            async_call_later,
        )

        async def _flush(now: datetime) -> None:  # noqa: ARG001
            self._recording_save_pending = False
            self._recording_save_cancel = None
            await self.async_persist_recording(hass)

        self._recording_save_cancel = async_call_later(hass, SAVE_DEBOUNCE_SECONDS, _flush)

    def cancel_recording_save(self) -> None:
        """Stop any pending recording-debounce flush (called on unload)."""
        if self._recording_save_cancel is not None:
            self._recording_save_cancel()
            self._recording_save_cancel = None
        self._recording_save_pending = False

    def schedule_hits_save(self, hass: HomeAssistant) -> None:
        """Persist the hit counts soon, collapsed.

         Review #4 F8: every automation_triggered used to read-modify-write
         the whole native_automations.yaml (and the old engine's behaviours
        .yaml before it) — a chatty presence automation turned the registry
         file into a churn magnet. Counts bump in memory immediately; the
         write joins the debounce, and unload (or this timer) lands it.
        """
        if self._hits_save_pending:
            return
        self._hits_save_pending = True
        from homeassistant.helpers.event import (  # function-local: purity guard
            async_call_later,
        )

        async def _flush(now: datetime) -> None:  # noqa: ARG001
            self._hits_save_pending = False
            self._hits_save_cancel = None
            await self.async_persist_native(hass)

        self._hits_save_cancel = async_call_later(hass, SAVE_DEBOUNCE_SECONDS, _flush)

    def cancel_hits_save(self) -> None:
        """Stop any pending hits-debounce flush (called on unload)."""
        if self._hits_save_cancel is not None:
            self._hits_save_cancel()
            self._hits_save_cancel = None
        self._hits_save_pending = False


async def async_setup(hass: HomeAssistant, config: dict) -> bool:  # noqa: ARG001
    hass.data.setdefault(DOMAIN, {})
    websocket_api.async_setup(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load rows from YAML, run the Phase 4 conversion, watch the event bus."""
    import voluptuous as vol  # function-local: purity guard
    from homeassistant.config_entries import (  # function-local: purity guard
        ConfigEntryNotReady,
    )
    from homeassistant.const import EVENT_STATE_CHANGED  # function-local: purity guard

    store = BehaviourStore(hass.config.path(CONFIG_DIR, BEHAVIOURS_FILE))
    try:
        behaviours = await hass.async_add_executor_job(store.load)
    except Exception as err:
        # Never start up "empty" over a damaged file: the next save would
        # overwrite it. Fail the setup loudly instead and let the user fix
        # or restore the YAML.
        _LOGGER.exception(
            "PHIL9000 could not load %s — fix or restore the file, then retry",
            store.path,
        )
        raise ConfigEntryNotReady(f"{store.path} is invalid: {type(err).__name__}: {err}") from err

    engine = BehaviourRegistry(behaviours)  # row container only: nothing feeds it

    # Whole-domain subscriptions need every state change, so we listen to all
    # entities and filter through the subscription model (cheap dict/set
    # lookups) instead of a fixed entity list that would miss new entities.
    # The model lives on the runtime so mutes can swap it without a reload.
    subscriptions = Subscriptions(
        entry.data[CONF_ENTITIES], entry.data.get(CONF_EXCLUDE_ENTITIES, ())
    )
    from homeassistant.helpers.entity_registry import (  # function-local: purity guard
        async_get as async_get_entity_registry,
    )

    is_noise = registry_is_noise(async_get_entity_registry(hass))
    # Analysis log: small persisted ring buffer shown under the activity
    # feed. Loaded leniently (never fails setup — it is decoration, not data).
    analysis_log_store = AnalysisLogStore(hass.config.path(CONFIG_DIR, ANALYSIS_LOG_FILE))
    recording_store = RecordingStore(hass.config.path(CONFIG_DIR, RECORDING_FILE))
    event_store = EventRingStore(hass.config.path(CONFIG_DIR, EVENT_RING_FILE))
    native_store = NativeAutomationStore(hass.config.path(CONFIG_DIR, NATIVE_AUTOMATIONS_FILE))
    # The four persisted buffers load in parallel, one executor job each.
    # The lenient three cannot raise; a damaged native registry is the same
    # loud ConfigEntryNotReady (retry, never start "empty" over the file)
    # as damaged behaviours.yaml above — previously a bad root there raised
    # raw AttributeError out of this constructor.
    load_stores: tuple[Any, ...] = (analysis_log_store, recording_store, event_store, native_store)
    results: list[Any] = await asyncio.gather(
        *(hass.async_add_executor_job(store.load) for store in load_stores),
        return_exceptions=True,
    )
    # Report the store that ACTUALLY failed (review #6: the message used to
    # name native_store.path whatever had broken). The lenient stores catch
    # their own damage, so in practice only the native registry can fail —
    # same loud ConfigEntryNotReady as damaged behaviours.yaml above.
    for loaded_store, result in zip(load_stores, results, strict=True):
        if isinstance(result, BaseException):
            if isinstance(result, asyncio.CancelledError):
                raise result
            # exc_info=result: the failure was captured, not raised, so the
            # implicit current-exception would be empty.
            _LOGGER.error(
                "PHIL9000 could not load %s — fix or restore the file, then retry",
                loaded_store.path,
                exc_info=result,
            )
            raise ConfigEntryNotReady(
                f"{loaded_store.path} is invalid: {type(result).__name__}: {result}"
            ) from result
    analysis_log_rows, recording_session, event_rows, native_rows = results
    runtime = Phil9000Runtime(
        engine=engine,
        store=store,
        subscriptions=subscriptions,
        is_noise=is_noise,
        options_snapshot=dict(entry.options),
        analysis_log=analysis_log_rows,
        analysis_log_store=analysis_log_store,
        recording=recording_session,
        recording_store=recording_store,
        event_rows=event_rows,
        event_store=event_store,
        native_automations=native_rows,
        native_store=native_store,
    )
    hass.data[DOMAIN][entry.entry_id] = runtime

    def _spawn(coro: Coroutine[Any, Any, Any]) -> None:
        """Start a tracked background task (see Phil9000Runtime.background_tasks)."""
        task = hass.async_create_task(coro)
        runtime.background_tasks.add(task)
        task.add_done_callback(runtime.background_tasks.discard)

    unsub = hass.bus.async_listen(EVENT_STATE_CHANGED, _event_handler(hass, runtime))
    entry.async_on_unload(unsub)
    # Event entities (buttons, remotes) fire "event"-type bus messages instead
    # of state changes — listen for them so presses reach the feed, Record
    # and the analysis digest.
    unsub_events = hass.bus.async_listen("event", _event_bus_handler(hass, runtime))
    entry.async_on_unload(unsub_events)
    # Hit counter: HA fires "automation_triggered" every time an automation
    # runs (the entity's registry unique_id is our record id). PHIL9000 owns
    # the count so the panel can show it even though HA exposes no counter.
    unsub_hits = hass.bus.async_listen("automation_triggered", _hit_counter_handler(hass, runtime))
    entry.async_on_unload(unsub_hits)
    # Legacy button devices (MQTT/Z2M remotes, older ZHA/deconz) deliver
    # presses through the device-trigger platform — no bus event, no state
    # change. Attach the way automations do so every button is visible with
    # zero per-device setup (see device_triggers.py and presses.py).
    from .device_triggers import async_start_press_watch  # function-local: purity guard

    stop_press_watch = await async_start_press_watch(
        hass, partial(_handle_trigger_press, hass, runtime)
    )
    entry.async_on_unload(stop_press_watch)

    # Phase 4: hand legacy engine-run rows over to Home Assistant. The create
    # gate's whitelist expands against the live state machine, so a fresh
    # boot must wait for startup to finish; an entry reload runs with the
    # whole household already present and converts immediately.
    async def _convert_legacy_rows() -> None:
        try:
            report = await conversion.async_run_conversion(hass, runtime)
        except Exception:  # noqa: BLE001 — a broken conversion must not sink setup
            _LOGGER.exception("PHIL9000 could not finish the legacy conversion")
        else:
            if report.converted:
                _LOGGER.info(
                    "PHIL9000 converted %d legacy behaviour(s) to Home Assistant automations",
                    len(report.converted),
                )

    if hass.is_running:
        _spawn(_convert_legacy_rows())
    else:
        from homeassistant.const import (  # function-local: purity guard
            EVENT_HOMEASSISTANT_START,
        )
        from homeassistant.core import callback  # function-local: purity guard

        @callback
        def _kick_conversion(_event: Event) -> None:
            _spawn(_convert_legacy_rows())

        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, _kick_conversion)
        )
    # No LLM route configured (and none installed)? The panel switches to a
    # simplified record flow: no notes, no Propose — Create automation
    # builds exactly what was demonstrated, mechanically. Recomputed on
    # record_status (agent integrations may appear after us), entry data
    # changes, and this initial evaluation.
    runtime.llm_available = analysis.llm_route_available(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    behaviour_id_schema = vol.Schema({vol.Required(ATTR_BEHAVIOUR_ID): str})
    hass.services.async_register(
        DOMAIN,
        SERVICE_CONFIRM_BEHAVIOUR,
        _status_service_handler(hass, entry, BehaviourStatus.CONFIRMED),
        schema=behaviour_id_schema,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DISMISS_BEHAVIOUR,
        _status_service_handler(hass, entry, BehaviourStatus.DISMISSED),
        schema=behaviour_id_schema,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RUN_ANALYSIS,
        _run_analysis_service_handler(hass, entry),
        schema=vol.Schema({}),
    )

    if entry.options.get(OPTION_ANALYSIS_ENABLED, False):
        from homeassistant.core import callback  # function-local: purity guard
        from homeassistant.helpers.event import (  # function-local: purity guard
            async_track_time_change,
        )

        @callback
        def _nightly(now) -> None:  # noqa: ANN001
            _spawn(_async_nightly_analysis(hass, entry, runtime))

        entry.async_on_unload(
            async_track_time_change(
                hass, _nightly, hour=NIGHTLY_HOUR, minute=NIGHTLY_MINUTE, second=0
            )
        )
        _LOGGER.debug("PHIL9000 nightly analysis scheduled (03:30)")

    await _async_ensure_ui(hass)
    if not hass.data.get(UI_REGISTERED_FLAG):
        # http/frontend are not up yet (early startup): register the panel
        # as soon as they load. Unsubscribed when the entry unloads.
        from homeassistant.const import (  # function-local: purity guard
            EVENT_COMPONENT_LOADED,
        )
        from homeassistant.core import callback  # function-local: purity guard

        @callback
        def _component_loaded(event: Event) -> None:
            if event.data.get("component") in ("frontend", "http"):
                _spawn(_async_ensure_ui(hass))

        entry.async_on_unload(hass.bus.async_listen(EVENT_COMPONENT_LOADED, _component_loaded))

    observed = runtime.observed_entities(hass)
    _LOGGER.debug(
        "PHIL9000 observing %d entities (%d domains), %d behaviours loaded",
        len(observed),
        len(subscriptions.domains),
        len(behaviours),
    )
    return True


async def _async_ensure_ui(hass: HomeAssistant) -> bool:
    """Serve the panel JS and add the sidebar panel (once per HA run)."""
    if hass.data.get(UI_REGISTERED_FLAG):
        return True
    if "http" not in hass.config.components or "frontend" not in hass.config.components:
        return False

    from homeassistant.components import (  # function-local: purity guard
        panel_custom,
    )
    from homeassistant.components.http import StaticPathConfig  # local: purity

    # Review #5 F10: one try for BOTH steps meant a panel registration that
    # threw after the static path landed left the path registered with no
    # flag to remember it — every retry re-registered the path, HA rejected
    # the duplicate, and the sidebar panel could never appear without a
    # full restart. Each step is now its own critical step with its own flag.
    if not hass.data.get(UI_STATIC_FLAG):
        try:
            await hass.http.async_register_static_paths(
                [
                    StaticPathConfig(
                        STATIC_URL_PATH,
                        os.path.join(os.path.dirname(__file__), "frontend"),
                        cache_headers=False,
                    )
                ]
            )
        except Exception:  # noqa: BLE001 — the integration works headless without UI
            _LOGGER.exception("Failed to register the PHIL9000 static paths")
            return False
        hass.data[UI_STATIC_FLAG] = True
    try:
        await panel_custom.async_register_panel(
            hass,
            webcomponent_name=PANEL_WEBCOMPONENT,
            frontend_url_path=PANEL_URL_PATH,
            sidebar_title="PHIL9000",
            sidebar_icon="mdi:eye-circle",
            module_url=f"{STATIC_URL_PATH}/panel.js?v={VERSION}",
            require_admin=False,
        )
    except Exception:  # noqa: BLE001 — the integration works headless without UI
        _LOGGER.exception("Failed to register the PHIL9000 sidebar panel")
        return False
    hass.data[UI_REGISTERED_FLAG] = True
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    runtime: Phil9000Runtime | None = hass.data[DOMAIN].pop(entry.entry_id, None)
    if runtime is not None:
        # Stop the world first: HA unsubscribes this entry's bus listeners
        # only after async_unload_entry returns, so events still arrive
        # while we flush. Without the flag an arriving press would re-capture
        # into the flushed session and re-arm the save debounce.
        runtime.stopped = True
        # Then stop the background tasks (review #5 F2): a nightly analysis
        # or legacy conversion still running would keep persisting against
        # this popped runtime and could land its write AFTER the flushes
        # below. Cancelling is safe by construction — every store write is
        # atomic (atomic_yaml_dump), so a cancelled save is no write.
        for task in list(runtime.background_tasks):
            task.cancel()
        runtime.background_tasks.clear()
        # Cancel any pending debounce flushes so they cannot fire against
        # this popped runtime, then flush the event ring, the recording
        # session and behaviours ourselves. Entry unload also runs on HA
        # shutdown, so this is the stop-flush. The recording matters most:
        # without this the last captures of a demonstration could die with
        # the dying loop — a crash mid-demonstration must not lose what the
        # user showed it.
        runtime.cancel_event_save()
        runtime.cancel_recording_save()
        runtime.cancel_hits_save()
        # The stop-flush is the one writer a stopped runtime still allows
        # (_async_guarded_save); closing the flag afterwards write-freezes
        # the popped runtime for good, late dispatches included (review #6).
        runtime.unload_flushing = True
        try:
            await runtime.async_flush_events(hass)
            await runtime.async_persist_recording(hass)
            await runtime.async_persist_native(hass)
            await runtime.async_persist_behaviours(hass)
            # The analysis log too (review #8 F4): lines written during the
            # unload window — the skip line, a run finishing in teardown —
            # used to die with the runtime.
            await runtime.async_persist_analysis_log(hass)
        finally:
            runtime.unload_flushing = False
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Pick up config changes with as little disruption as possible.

    Entity selection (domains, explicit ids, mutes) lives entirely in the
    runtime's Subscriptions object, so data-only changes are swapped in
    place: no reload, live panel subscriptions keep streaming, and a mute
    takes effect on the next event. Options changes can alter the nightly
    analysis schedule, so those still reload the entry.
    """
    runtime: Phil9000Runtime | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is not None and dict(entry.options) == runtime.options_snapshot:
        runtime.llm_available = analysis.llm_route_available(hass, entry)
        runtime.subscriptions = Subscriptions(
            entry.data.get(CONF_ENTITIES, []), entry.data.get(CONF_EXCLUDE_ENTITIES, ())
        )
        return
    # Fire-and-forget per HA's update-listener pattern: awaiting a reload
    # from inside the listener can re-enter setup while the entry is being
    # updated. The task is tracked, so tests block on it via block_till_done.
    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))


# -- observation → feed, ring and recording ----------------------------------


def _event_handler(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
):  # noqa: ANN202
    """Translate state_changed events into the feed and the recording session."""
    from homeassistant.core import callback  # function-local: purity guard

    @callback
    def handle_event(event: Event) -> None:
        if runtime.stopped:
            return  # unload window: HA has not unsubscribed us yet (see async_unload_entry)
        new_state = event.data.get("new_state")
        entity_id = event.data["entity_id"]
        if new_state is None:  # entity removed
            return
        if entity_id.startswith("event."):
            # Event entities do mirror their last event type as state, but
            # repeat firings of the same type write no state row at all:
            # the "event"-bus listener owns that domain (see
            # _event_bus_handler), so handling state rows here would both
            # double and thin the press history.
            return
        old_state = event.data.get("old_state")
        if old_state is not None and old_state.state == new_state.state:
            # Attribute-only change: it would flood the activity feed
            # (chatty sensors update attributes constantly).
            return
        observation = Observation(
            entity_id=entity_id,
            new_state=new_state.state,
            old_state=old_state.state if old_state else None,
            timestamp=new_state.last_changed,
        )
        observed = runtime.subscriptions.matches(entity_id, runtime.is_noise)
        mode = runtime.recording.mode
        if not observed and mode != "action":
            return  # unobserved: not in the feed, nothing to capture
        if observed:
            _publish_activity(runtime, observation)
            if mode is not None:
                _capture_recording(hass, runtime, mode, observation)
        else:
            # Action capture on an unobserved entity: a deliberate change to a
            # device the user chose to replay later. Capture only.
            _capture_recording(hass, runtime, "action", observation)

    return handle_event


def _ingest_press(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    entity_id: str,
    event_name: str,
    when: datetime,
) -> None:
    """Feed one press (event entity or legacy device trigger) into everything.

    Ring buffer (history), live feed and recording capture, with
    ``new_state = event type`` (single/double/toggle/…).
    """
    observation = Observation(
        entity_id=entity_id,
        new_state=event_name,
        old_state=None,  # an event has no previous state
        timestamp=when,
    )
    row = {
        "entity_id": entity_id,
        "at": observation.timestamp.isoformat(),
        "old_state": None,
        "new_state": event_name,
        "event": True,
    }
    runtime.event_rows.append(row)
    del runtime.event_rows[:-EVENT_RING_LIMIT]
    runtime.schedule_event_save(hass)
    _push_activity_row(runtime, row)
    if runtime.recording.mode is not None:
        # Presses are always real activity: skip the state-transition
        # noise rules (there is no previous state to compare against).
        _capture_recording(hass, runtime, runtime.recording.mode, observation, skip_noise=True)


async def _handle_trigger_press(
    hass: HomeAssistant, runtime: Phil9000Runtime, entity_id: str, event_name: str
) -> None:
    """Feed one device-trigger press (legacy remotes) into everything.

    The third ingest path, beside the state-changed and "event" bus
    listeners — so it carries the same unload-window guard (review #8 F1):
    HA may fire an attached trigger while we are tearing down, and an
    unguarded press would re-capture into the popped runtime and re-arm
    the event-save debounce against it.
    """
    if runtime.stopped:
        return  # unload window: same reason as the two bus listeners
    from homeassistant.util import dt as dt_util  # function-local: purity guard

    if not runtime.subscriptions.matches(entity_id, runtime.is_noise):
        return
    _ingest_press(hass, runtime, entity_id, event_name, dt_util.utcnow())


def _event_bus_handler(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
):  # noqa: ANN202
    """Translate event-entity firings (buttons, remotes) into feed rows.

    HA's event-entity contract fires a bus event of type "event" carrying
    ``{entity_id, event_type}`` — the press never touches the state machine,
    so this listener is the only way PHIL9000 can see it.
    """
    from homeassistant.core import callback  # function-local: purity guard

    @callback
    def handle_event(event: Event) -> None:
        if runtime.stopped:
            return  # unload window: HA has not unsubscribed us yet (see async_unload_entry)
        if event.event_type != "event":
            return  # everything else on the bus is not an event-entity firing
        data = event.data or {}
        entity_id = data.get("entity_id")
        event_name = data.get("event_type")
        if not isinstance(entity_id, str) or not isinstance(event_name, str) or not event_name:
            return
        if not runtime.subscriptions.matches(entity_id, runtime.is_noise):
            return
        _ingest_press(hass, runtime, entity_id, event_name, event.time_fired)

    return handle_event


def _hit_counter_handler(hass: HomeAssistant, runtime: Phil9000Runtime):  # noqa: ANN202
    """Count Home Assistant runs of automations PHIL9000 created.

    HA fires ``automation_triggered`` (data: name + entity_id) every time an
    automation runs, but exposes no counter on it. The automation entity's
    registry unique_id is the config item id — which for PHIL9000 automations
    is exactly the registry row id — so the mapping back is direct. Counts
    persist immediately (household automations fire at human frequency; a
    write per hit is cheap) and survive refinements, which rebuild the row
    carrying the counter over.
    """
    from homeassistant.helpers import entity_registry as er  # function-local: purity guard

    async def handle_triggered(event: Event) -> None:
        if runtime.stopped:
            return  # unload window: HA has not unsubscribed us yet (see async_unload_entry)
        entity_id = (event.data or {}).get("entity_id")
        if not isinstance(entity_id, str) or not entity_id.startswith("automation."):
            return
        registry_entry = er.async_get(hass).async_get(entity_id)
        item_id = registry_entry.unique_id if registry_entry is not None else None
        if not item_id:
            return
        record = next((r for r in runtime.native_automations if r.id == item_id), None)
        if record is None:
            return  # an HA automation PHIL9000 did not create
        record.hits += 1
        # In memory immediately, on disk debounced (see schedule_hits_save):
        # the panel reads runtime rows, not the file, and the registry
        # lookup above is a dict read, not IO — the write was the cost.
        runtime.schedule_hits_save(hass)

    return handle_triggered


def _push_activity_row(runtime: Phil9000Runtime, row: dict) -> None:
    """Push one feed row to live activity subscribers (best effort)."""
    for subscriber in list(runtime.activity_subscribers):
        try:
            subscriber(row)
        except Exception:  # noqa: BLE001 — a stale connection must not break observing
            _LOGGER.debug("PHIL9000 activity subscriber failed", exc_info=True)


def _publish_activity(runtime: Phil9000Runtime, observation: Observation) -> None:
    """Push a live feed row to the panel's activity subscribers (best effort)."""
    if not runtime.activity_subscribers:
        return
    if is_feed_noise({"old_state": observation.old_state, "new_state": observation.new_state}):
        return  # availability bookkeeping or no known previous state
    _push_activity_row(
        runtime,
        {
            "entity_id": observation.entity_id,
            "at": observation.timestamp.isoformat(),
            "old_state": observation.old_state,
            "new_state": observation.new_state,
        },
    )


def _capture_recording(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    kind: str,
    observation: Observation,
    *,
    skip_noise: bool = False,
) -> None:
    """Append a live state change (or event firing) to the recording session.

    Saved immediately with the push: a crash mid-demonstration must not
    lose what the user deliberately showed it.
    """
    if kind == "action" and not is_actionable_capture(observation.entity_id):
        # Sensing-only domains (temperature, motion, doors, presence) and the
        # press stream are never a demonstrated action — nothing replays them,
        # and while the user demonstrates real devices they would bury the
        # capture list in noise (live report: action recording "filled with
        # sensor data"). Trigger capture is untouched: sensing is what
        # triggers are made of.
        return
    if not skip_noise and is_feed_noise(
        {"old_state": observation.old_state, "new_state": observation.new_state}
    ):
        # Availability bookkeeping — and HA's startup restore of every known
        # entity (a restored switch writing "off", a first-seen entity's
        # "None -> state") — is never a demonstration: with recording armed
        # across a restart, these walls would bury the real captures.
        return
    runtime.recording.capture(
        kind,
        observation.entity_id,
        observation.old_state,
        observation.new_state,
        observation.timestamp,
    )
    runtime.push_recording()
    # Debounced, like the event ring: an untracked fire-and-forget task can
    # be dropped by shutdown; the unload flush is the guaranteed stop-write.
    runtime.schedule_recording_save(hass)


# -- confirm / dismiss services -------------------------------------------


async def _async_require_admin(
    hass: HomeAssistant, call: ServiceCall, entry: ConfigEntry
) -> Phil9000Runtime:
    """Shared service-handler preamble: admin gate, then the runtime.

    Confirm/dismiss decide whether PHIL9000 acts; run_analysis rewrites
    candidate definitions. Actions execute with the integration's
    authority, so only admin users may amend. System calls (no user) stay
    allowed for automations. One implementation so the auth rule cannot
    drift between services — and any future service gets it for free.
    """
    from homeassistant.exceptions import (  # function-local: purity guard
        ServiceValidationError,
        Unauthorized,
    )

    user_id = call.context.user_id
    if user_id is not None:
        user = await hass.auth.async_get_user(user_id)
        if user is None or not user.is_admin:
            _LOGGER.warning("Rejected %s call by non-admin user %s", DOMAIN, user_id)
            raise Unauthorized(call.context)
    runtime: Phil9000Runtime | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        raise ServiceValidationError(NOT_LOADED)
    return runtime


def _status_service_handler(hass: HomeAssistant, entry: ConfigEntry, status: BehaviourStatus):  # noqa: ANN202
    """Build a confirm/dismiss service handler for this config entry."""

    async def handle(call: ServiceCall) -> None:
        from homeassistant.exceptions import (  # function-local: purity guard
            ServiceValidationError,
        )

        runtime = await _async_require_admin(hass, call, entry)
        behaviour_id = call.data[ATTR_BEHAVIOUR_ID]
        try:
            behaviour = await runtime.async_set_status(hass, behaviour_id, status)
        except learned.LearnedCreateError as err:
            # Confirming a row that cannot become an automation (rejected,
            # or a compile/validation refusal): the reason is the message.
            raise ServiceValidationError(str(err)) from err
        except ValueError as err:
            raise ServiceValidationError(
                f"Unknown behaviour id {behaviour_id!r}. Behaviour ids are listed "
                f"in {hass.config.path(CONFIG_DIR, BEHAVIOURS_FILE)}."
            ) from err
        if status is BehaviourStatus.CONFIRMED:
            # Confirmation creates (or retries creating) the automation and
            # the engine row goes away: Home Assistant runs it from now on.
            _LOGGER.info(
                "Behaviour %r confirmed: created its Home Assistant automation", behaviour.name
            )
        else:
            _LOGGER.info("Behaviour %r is now %s", behaviour.name, behaviour.status.value)

    return handle


# -- LLM analysis (optional, Milestone 5) -------------------------------------


def _run_analysis_service_handler(hass: HomeAssistant, entry: ConfigEntry):  # noqa: ANN202
    """phil9000.run_analysis: on-demand history analysis via the conversation agent."""

    async def handle(call: ServiceCall) -> None:  # noqa: ARG001
        from homeassistant.exceptions import (  # function-local: purity guard
            ServiceValidationError,
        )

        runtime = await _async_require_admin(hass, call, entry)
        try:
            await analysis.async_run_analysis(hass, entry, runtime, trigger="service")
        except analysis.AnalysisUnavailableError as err:
            raise ServiceValidationError(str(err)) from err

    return handle


async def _async_nightly_analysis(
    hass: HomeAssistant, entry: ConfigEntry, runtime: Phil9000Runtime
) -> None:
    if runtime.stopped:  # unloaded between the timer firing and the task starting
        return
    try:
        await analysis.async_run_analysis(hass, entry, runtime, trigger="nightly")
    except analysis.AnalysisUnavailableError as err:
        _LOGGER.warning("Scheduled PHIL9000 analysis skipped: %s", err)


# -- persistence ------------------------------------------------------------


async def _async_save(hass: HomeAssistant, runtime: Phil9000Runtime) -> None:
    await runtime.async_persist_behaviours(hass)
