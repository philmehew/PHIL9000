"""The per-config-entry runtime object (from __init__.py).

Phil9000Runtime owns the loaded stores, the locks and the persistence
methods. The lock-order invariant in the class docstring is load-bearing
(AGENTS.md) and moved with it, unchanged. No Home Assistant imports at
module level (purity guard).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import learned
from .const import (
    SAVE_DEBOUNCE_SECONDS,
)
from .models import (
    Behaviour,
    BehaviourStatus,
    NativeAutomationRecord,
)
from .recording import RecordingSession
from .subscriptions import Subscriptions
from .yaml_store import (
    AnalysisLogStore,
    BehaviourStore,
    EventRingStore,
    NativeAutomationStore,
    RecordingStore,
)

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class Phil9000Runtime:
    """Per-config-entry runtime state, stored in hass.data[DOMAIN]."""

    # The loaded rows (candidates + dismissed memory + any legacy CONFIRMED
    # row awaiting the user's retry), keyed by id. The detector is retired; the live matcher
    # now lives in ``support`` as a history checker, so this is a plain row
    # container.
    behaviours: dict[str, Behaviour]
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
    # Live device-trigger press map (entity_id, kind) -> trigger config,
    # replaced wholesale by every press-watch pass (see device_triggers).
    # A synthesized ``event.*`` press identity has no entity anywhere in HA:
    # the ONLY thing that fires it is this config, so Create compiles
    # `platform: device` triggers from it instead of the dead state shape.
    press_triggers: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    # Background tasks this entry started (nightly
    # analysis). Fire-and-forget tasks outlived the entry —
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
    # The analysis log's own write lock: a run's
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

        task.cancel() cannot recall a coroutine that already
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
        behaviour = self.behaviours.get(behaviour_id)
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
                list(self.behaviours.values()),
                "behaviours.yaml",
            )

    async def async_persist_analysis_log(self, hass: HomeAssistant) -> None:
        """Write the analysis log file under its own lock; a log write must
        never sink a run (shared guarded-save policy: _async_guarded_save).
        The lock is what keeps two overlapping persists (run finally +
        busy-skip) from landing the older snapshot last."""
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
        """Confirm a candidate by CREATING its native automation.

        The single gate both the panel's Create button and the confirm
        service go through: compile → validate → write in HA (learned.py).
        The candidate row is removed by the create path; a demonstration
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

        Confirmation always means "create the Home Assistant
        automation" (the engine runs nothing): a CANDIDATE goes through the
        create gate, and a legacy CONFIRMED row — one that predates drafts —
        retries through the same gate. A dismissed pattern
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
        target = self.behaviours.get(proposal_id)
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

        Lock ordering: this lock is the OUTERMOST one. Its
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

        Counts bump in memory immediately and the write joins the
        debounce (unload or this timer lands it): hit counting must never
        read-modify-write the whole registry file per event.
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


async def _async_save(hass: HomeAssistant, runtime: Phil9000Runtime) -> None:
    await runtime.async_persist_behaviours(hass)
