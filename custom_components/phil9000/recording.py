"""Recorded teaching sessions: user-demonstrated triggers and actions.

Pure Python — no Home Assistant imports (guarded by tests/test_purity.py).

The Record flow: the user arms **trigger** capture and performs (or waits for)
the events that mark a situation, then arms **action** capture and performs the
change the automation should later replay. Recorded items are reviewed and
pruned in the panel; the LLM turns the demonstration (plus the user's notes)
into a full automation proposal, which the user refines by chat and finally
creates as a CONFIRMED behaviour — the rule was taught explicitly, so it skips
the candidate phase (unlike LLM-discovered patterns from analyser.py).

This module owns the session model and the deterministic compile
(``direct_native_automation``, ``state_to_action``); the prompts moved to
``prompts`` and the automation summaries to ``automation_presentation``
. Capturing events and calling the agent are Home Assistant
concerns (see events.py and agent.py).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .models import (
    BehaviourAction,
    action_to_script_call,
    ensure_utc,
)
from .presses import is_event_entity, jinja_str

MODES = frozenset({"trigger", "action"})
# Per-mode capture caps: a chatty sensor in trigger mode must not flood the
# session (or the recording file); the oldest captures drop first.
MAX_ITEMS_PER_MODE = 100
BEHAVIOUR_ID_PREFIX = "rec-"

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# to_state wildcard: match any new state (entities whose state never repeats).
ANY_CHANGE = "*"

# Service verb pairs that undo each other on the same entity. A flat build
# (no `choose`) runs EVERY action for EVERY trigger, so a demo that recorded
# both halves of a toggle pair without recording which press each half
# answers would emit turn_on then turn_off after either press — the last one
# always wins and the target can never reach the first state. The compile
# refuses that shape (see direct_native_automation); the pairs are a table so
# the rule is one edit, and every verb state_to_action can emit is covered.
OPPOSING_SERVICE_PAIRS = (
    ("turn_on", "turn_off"),
    ("open_cover", "close_cover"),
    ("lock", "unlock"),
    ("media_play", "media_pause"),
)


def mint_id() -> str:
    """One fresh automation id for a demonstrated proposal.

    The shape is a persisted-format contract — ``rec-`` + 12 hex chars,
    what the panel routes on and what tests pin. Behaviour rows mint a
    bare ``hex[:12]`` (models.py) on purpose: two different id spaces,
    deliberately not unified.
    """
    return f"{BEHAVIOUR_ID_PREFIX}{uuid.uuid4().hex[:12]}"


def normalise_press_state(to_state: str) -> str:
    """Canonical to_state used for evidence, keys and the direct build.

    An empty state or a press timestamp never recurs as an exact match, so both
    are treated as any-change. Every discovery route uses THIS function so a
    demonstration and a learned pattern built from the same presses land on the
    same signature/trigger key (the one signature space, decision E2).
    """
    return ANY_CHANGE if (not to_state or _looks_like_timestamp(to_state)) else to_state


# Domains that only *sense* the world (or are press streams). A change here
# is never a demonstration of an action: nobody replays "temperature was
# 22.5" or "the door sensor read on", so action-mode capture skips them even
# for unobserved entities — otherwise a recording session fills with sensor
# chatter while the user is busy demonstrating real devices. Triggers are
# unaffected: sensing domains are exactly what trigger capture is for.
SENSING_DOMAINS = frozenset(
    {
        "assist_satellite",
        "binary_sensor",
        "camera",
        "date",
        "datetime",
        "device_tracker",
        "event",
        "image",
        "location",
        "person",
        "sensor",
        "stt",
        "sun",
        "time",
        "tts",
        "update",
        "wake_word",
        "weather",
    }
)


def is_actionable_capture(entity_id: str) -> bool:
    """Whether a state change to entity_id may be captured as a demonstrated action."""
    return entity_id.partition(".")[0] not in SENSING_DOMAINS


def _looks_like_timestamp(state: str) -> bool:
    """True for datetime-shaped states (input_button helpers report press time)."""
    if not state or not state[0].isdigit():
        return False
    try:
        datetime.fromisoformat(state)
    except ValueError:
        return False
    return True


@dataclass(slots=True)
class RecordedItem:
    """One captured state change, tagged to the trigger or action bucket."""

    entity_id: str
    from_state: str | None
    to_state: str
    at: datetime
    item_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    # The device-trigger block that fired a legacy press (platform/domain/
    # device_id/type/subtype), captured live from the press watch. None for
    # plain state changes and for captures made before v0.20.0: a press row
    # without it can only name the synthesized ``event.*`` id, which no
    # integration provides — the compiler refuses those instead of emitting
    # a trigger that can never fire (see direct_native_automation).
    trigger_config: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "item_id": self.item_id,
            "entity_id": self.entity_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "at": self.at.astimezone(UTC).isoformat(),
        }
        if self.trigger_config is not None:
            data["trigger_config"] = self.trigger_config
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordedItem:
        raw_config = data.get("trigger_config")
        return cls(
            entity_id=str(data["entity_id"]),
            from_state=data.get("from_state"),
            to_state=str(data["to_state"]),
            at=ensure_utc(datetime.fromisoformat(str(data["at"]))),
            item_id=str(data.get("item_id") or uuid.uuid4().hex[:8]),
            trigger_config=dict(raw_config) if isinstance(raw_config, dict) else None,
        )


@dataclass(slots=True)
class RecordingSession:
    """The single household recording session (mode + captures + notes + proposal)."""

    mode: str | None = None  # None | "trigger" | "action"
    triggers: list[RecordedItem] = field(default_factory=list)
    actions: list[RecordedItem] = field(default_factory=list)
    notes: str = ""
    proposal: dict[str, Any] | None = None
    # Id of the pending candidate behaviour the proposal was materialized as
    # in the store: refines rewrite it in place, confirming it (in the list
    # or via Create) keeps the id stable, discarding removes it.
    proposal_id: str | None = None
    started_at: datetime | None = None
    # Monotonic mutation counter (never persisted): structural changes bump
    # it, so an LLM pass can re-check — under the runtime's command lock,
    # just before staging — whether the session it sent the model is still
    # the session on screen. Only STRUCTURAL commands touch it (mode flips,
    # removes, clears, notes, staging): arriving captures must not abort a
    # proposal the model is already writing, so capture() deliberately does
    # not bump.
    changes: int = 0

    @property
    def taught_entities(self) -> tuple[str, ...]:
        """Every entity the demonstration taught, triggers then actions.

        The one extraction both recording gates share; the whitelist rule
        itself stays in build_allowed_entities.
        """
        return tuple(item.entity_id for item in self.triggers) + tuple(
            item.entity_id for item in self.actions
        )

    def touch(self) -> None:
        """Record that the session changed (invalidates in-flight passes)."""
        self.changes += 1

    # -- capture ----------------------------------------------------------

    def _bucket(self, kind: str) -> list[RecordedItem]:
        """The capture bucket for a kind; unknown kinds are a caller bug.

        Mirrors set_mode's guard: ``kind`` is public surface (websocket and
        the state listener pass it), and silently filing an unrecognised
        kind in the ACTIONS bucket would turn a typo into demonstrated
        actions.
        """
        if kind not in MODES:
            raise ValueError(f"unknown capture kind {kind!r}")
        return self.triggers if kind == "trigger" else self.actions

    def set_mode(self, mode: str | None) -> None:
        """Arm a capture mode ("trigger"/"action") or disarm with None/"off"."""
        if mode == "off":
            mode = None
        if mode is not None and mode not in MODES:
            raise ValueError(f"unknown recording mode {mode!r}")
        self.mode = mode
        if mode is not None and self.started_at is None:
            self.started_at = datetime.now(UTC)
        self.touch()

    def capture(
        self,
        kind: str,
        entity_id: str,
        from_state: str | None,
        to_state: str,
        at: datetime,
        trigger_config: dict[str, Any] | None = None,
    ) -> RecordedItem:
        """Append a captured row to its bucket (capped, oldest dropped)."""
        item = RecordedItem(
            entity_id=entity_id,
            from_state=from_state,
            to_state=to_state,
            at=at,
            trigger_config=trigger_config,
        )
        bucket = self._bucket(kind)
        bucket.append(item)
        if len(bucket) > MAX_ITEMS_PER_MODE:
            del bucket[:-MAX_ITEMS_PER_MODE]
        # No touch(): an arriving press must not invalidate a proposal pass
        # already in flight — the counter guards STRUCTURAL commands (mode
        # flips, clears, staging) that would strand or wipe a result.
        return item

    def remove(self, kind: str, item_id: str) -> bool:
        """Delete one captured item; False when the id is unknown."""
        bucket = self._bucket(kind)
        for index, item in enumerate(bucket):
            if item.item_id == item_id:
                del bucket[index]
                self.touch()
                return True
        return False

    def clear_kind(self, kind: str) -> int:
        """Empty one capture bucket (the panel's clear-all); rows removed."""
        bucket = self._bucket(kind)
        count = len(bucket)
        bucket.clear()
        self.touch()
        return count

    def clear(self) -> None:
        """Discard everything (called after the behaviour is created)."""
        self.mode = None
        self.triggers = []
        self.actions = []
        self.notes = ""
        self.proposal = None
        self.proposal_id = None
        self.touch()
        self.started_at = None

    def holds_work(self, current_id: str | None = None) -> bool:
        """True unless the session is idle or holds only ``current_id``'s proposal.

        Both refine passes stage onto the session, so they must refuse while
        it holds unsaved captures or a proposal for *something else* — Create
        or Discard first. A session whose only content is the proposal for
        ``current_id`` is exactly a re-refine and is allowed. One method
        guards both passes so their rules cannot drift apart.
        """
        if self.mode is not None or self.triggers or self.actions:
            return True
        if self.notes.strip():
            return True
        if self.proposal is None:
            return False
        proposal_id = self.proposal_id
        if proposal_id is None and isinstance(self.proposal, dict):
            # A staged native revision carries its id inside the proposal.
            proposal_id = self.proposal.get("automation_id")
        return proposal_id != current_id

    # -- serialisation ------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "triggers": [i.to_dict() for i in self.triggers],
            "actions": [i.to_dict() for i in self.actions],
            "notes": self.notes,
            "proposal": self.proposal,
            "proposal_id": self.proposal_id,
            "started_at": self.started_at.isoformat() if self.started_at else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordingSession:
        """Lenient load: unknown fields ignored, broken items skipped."""
        session = cls()
        mode = data.get("mode")
        if mode in MODES:
            session.mode = str(mode)
        started = data.get("started_at")
        if isinstance(started, str):
            try:
                session.started_at = ensure_utc(datetime.fromisoformat(started))
            except ValueError:
                session.started_at = None
        session.notes = str(data.get("notes") or "")
        if isinstance(data.get("proposal"), dict):
            session.proposal = data["proposal"]
        if isinstance(data.get("proposal_id"), str) and data["proposal_id"]:
            session.proposal_id = data["proposal_id"]
        for key, bucket in (("triggers", session.triggers), ("actions", session.actions)):
            raw = data.get(key)
            if not isinstance(raw, list):
                continue
            # Keep the NEWEST captures, matching live capture (add() drops the
            # oldest): a session persisted over the cap then reloaded (HA
            # restart mid-demonstration) must not discard the rows the user has
            # most recently demonstrated.
            for item in raw[-MAX_ITEMS_PER_MODE:]:
                if not isinstance(item, dict) or not item.get("entity_id") or not item.get("at"):
                    continue
                try:
                    bucket.append(RecordedItem.from_dict(item))
                except (KeyError, TypeError, ValueError):
                    # KeyError too: from_dict reads the required keys directly,
                    # and a hand-edited row missing one must skip, not raise
                    # out of the load and fail the whole integration setup.
                    continue  # skip unreadable rows rather than lose the session
        return session


def _event_type_condition(press_kind: str) -> list[dict[str, Any]]:
    """A press branch on an event entity, matched on the ``event_type``
    state attribute — the state itself is the press timestamp. The
    ``is not none`` guard covers HA firing for a removed entity."""
    return [
        {
            "condition": "template",
            "value_template": (
                "{{ trigger.to_state is not none and"
                " trigger.to_state.attributes.event_type"
                f" == {jinja_str(press_kind)}"
                " }}"
            ),
        }
    ]


def _trigger_id_condition(trigger_id: str) -> list[dict[str, Any]]:
    """A press branch: a timestamp (or any-change) capture cannot be
    matched by state — HA sets trigger.id, so branch on that instead."""
    return [
        {
            "condition": "template",
            "value_template": f"{{{{ trigger.id == '{trigger_id}' }}}}",
        }
    ]


def _recorded_press_config(
    item: RecordedItem,
    press_triggers: Mapping[tuple[str, str], Mapping[str, Any]] | None,
) -> dict[str, Any] | None:
    """The device-trigger block to copy for one capture, if the press has one.

    Row first (captured live, the demonstration's own proof), then the watch's
    live map keyed by (id, kind) — the latter revives demonstrations recorded
    before configs were kept, as long as the button is still observed.
    """
    if item.trigger_config is not None:
        return dict(item.trigger_config)
    if press_triggers is not None:
        config = press_triggers.get((item.entity_id, normalise_press_state(item.to_state)))
        return dict(config) if config is not None else None
    return None


def _action_targets(action: dict[str, Any]) -> set[str]:
    """Every entity id one compiled action targets.

    ``action_to_script_call`` writes ``target: {entity_id: ...}``; the
    shorthand spellings are read too, so an enriched or hand-built action
    cannot slip past the conflict check by naming its target differently.
    """
    target = action.get("target")
    entities: Any = target.get("entity_id") if isinstance(target, dict) else None
    if entities is None:
        entities = action.get("entity_id")
    if entities is None and isinstance(action.get("data"), dict):
        entities = action["data"].get("entity_id")
    if isinstance(entities, str):
        return {entities}
    if isinstance(entities, list):
        return {str(entity) for entity in entities}
    return set()


def _opposing_action_conflict(actions: list[Any]) -> str | None:
    """The first same-entity opposing-service pair in a flat action list.

    Returns a description for the refusal message, or None when no two
    actions on one entity undo each other. Non-action entries (a ``choose``
    block is conditional, never flat) carry no service and are skipped.
    """
    seen: dict[tuple[str, str], set[str]] = {}
    for action in actions:
        if not isinstance(action, dict):
            continue
        service = action.get("action") or action.get("service")
        if not isinstance(service, str) or "." not in service:
            continue
        domain, _, verb = service.partition(".")
        for entity_id in _action_targets(action):
            verbs = seen.setdefault((domain, entity_id), set())
            for first, second in OPPOSING_SERVICE_PAIRS:
                if verb not in (first, second):
                    continue
                other = second if verb == first else first
                if other in verbs:
                    return f"{domain}.{verb} and {domain}.{other} on {entity_id}"
            verbs.add(verb)
    return None


def flat_toggle_conflict(triggers: list[Any], actions: list[Any]) -> str | None:
    """The opposing pair a multi-trigger flat build would replay, if any.

    THE one rule: a single-trigger build replays its actions in order on
    purpose (one press, several steps), so only several triggers make two
    opposing services mutually exclusive. Shared by the deterministic build
    (which refuses before staging) and the config validator (which refuses a
    staged or refined draft at Create), so build and gate cannot drift.

    Known false positive, accepted: a multi-trigger "flash" demo
    (turn_on → delay → turn_off on one entity) is refused too. Recorded
    demonstrations cannot produce a delay, so capture cannot reach the
    shape; a hand-written or refined draft that does gets a refusal with
    instructions, which is the safer direction for a contradictory pair.
    """
    if len(triggers) < 2:
        return None
    return _opposing_action_conflict(actions)


class AmbiguousDemonstrationError(ValueError):
    """The compile cannot tell which recorded action answers which press.

    Raised where the demonstration is real and replayable but a flat
    multi-trigger build would run opposing services after every press (the
    ``flat_toggle_conflict`` shape). The recorded path steps down to the
    model with one narrow question — *which action answers which press* —
    and :func:`assemble_paired_automation` builds the ``choose`` from the
    compiler's own parts. The model never writes YAML and never writes a
    trigger.

    Subclasses ``ValueError`` so a handler that has not learned the fallback
    still treats an uncaught instance as a refusal.
    """

    def __init__(
        self,
        message: str,
        *,
        triggers: list[dict[str, Any]],
        branch_conditions: list[list[dict[str, Any]]],
        actions: list[dict[str, Any]],
        positions: list[str],
    ) -> None:
        super().__init__(message)
        # The compiled trigger block, verbatim (ids included), exactly what
        # the assembler copies.
        self.triggers = triggers
        # One condition list per RECORDED press position: an event entity's
        # presses share one trigger, so the branch condition — not the id —
        # is what tells them apart.
        self.branch_conditions = branch_conditions
        # Every replayable recorded action, in recorded order; the model's
        # assignment indexes into THIS list.
        self.actions = actions
        # The compiled trigger id per recorded press position (context for
        # the prompt; the pairing keys are the positions `p1..pN`).
        self.positions = positions


def assemble_paired_automation(
    ambiguity: AmbiguousDemonstrationError,
    pairing: Any,
) -> dict[str, Any]:
    """Build the paired ``choose`` from the model's action→press assignment.

    ``pairing`` is ``{"p1": [0], "p2": [1]}`` — recorded press position →
    indices into :attr:`AmbiguousDemonstrationError.actions`. This is the
    recorded-path containment net: the assignment must be a permutation of
    what was demonstrated (every action exactly once, no empty branch, only
    the positions the compile emitted), and the assembly uses nothing but
    the compile's own triggers, branch conditions and action entries.

    Raises ``ValueError`` with the remedy when the pairing cannot be built;
    the caller falls back to the original refusal message.
    """
    count = len(ambiguity.positions)
    for first in range(count):
        for second in range(first + 1, count):
            if ambiguity.branch_conditions[first] == ambiguity.branch_conditions[second]:
                raise ValueError(
                    "two recorded presses compile to the same trigger condition — "
                    "nothing can tell them apart; re-record it with each action "
                    "straight after the press it answers"
                )
    if not isinstance(pairing, Mapping):
        raise ValueError('the pairing reply is not a JSON object like {"pairing": {"p1": [0]}}')
    by_key = {str(key): value for key, value in pairing.items()}
    expected = [f"p{index + 1}" for index in range(count)]
    if set(by_key) != set(expected):
        unknown = sorted(set(by_key) - set(expected))
        missing = sorted(set(expected) - set(by_key))
        raise ValueError(
            f"the pairing must name exactly the recorded presses {expected} "
            f"(unknown: {unknown or 'none'}, missing: {missing or 'none'})"
        )
    assigned: dict[str, list[int]] = {}
    used: list[int] = []
    for label in expected:
        indices = by_key[label]
        if not isinstance(indices, list) or not indices:
            raise ValueError(f"branch {label} must list at least one recorded action index")
        for raw in indices:
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"branch {label} holds {raw!r} — action indices must be integers")
            if not 0 <= raw < len(ambiguity.actions):
                raise ValueError(
                    f"branch {label} names action {raw}, but only "
                    f"0..{len(ambiguity.actions) - 1} were recorded"
                )
        assigned[label] = list(indices)
        used.extend(indices)
    if sorted(used) != list(range(len(ambiguity.actions))):
        raise ValueError(
            "every recorded action must be assigned to exactly one press — "
            "nothing added, nothing dropped, nothing twice"
        )
    branches = [
        {
            "conditions": [dict(condition) for condition in ambiguity.branch_conditions[index]],
            "sequence": [
                dict(ambiguity.actions[action_index]) for action_index in assigned[f"p{index + 1}"]
            ],
        }
        for index in range(count)
    ]
    return {
        "triggers": [dict(trigger) for trigger in ambiguity.triggers],
        "actions": [{"choose": branches}],
        "mode": "single",
    }


def direct_native_automation(
    session: RecordingSession,
    *,
    press_triggers: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    require_actions: bool = True,
) -> dict[str, Any]:
    """The no-LLM native configuration: exactly what was demonstrated.

    Actions land in the trigger bucket they were recorded in (the actions
    between trigger N and trigger N+1 belong to trigger N). When every
    trigger owns at least one, the demo was a toggle-pair → one `choose`
    branching per recorded trigger; otherwise the actions replay flat after
    the triggers. Sensing-domain captures are skipped by state_to_action.

    Press captures carrying a device-trigger config (legacy MQTT/Z2M buttons:
    no entity, the press stream is reached only through the device-trigger
    platform) compile to that config COPIED VERBATIM with an ``id`` — the
    same block the automation editor writes, the only thing that fires. One
    trigger per distinct config; kind filtering lives inside the trigger, so
    a single-press demo needs no conditions and a paired demo branches on
    ``trigger.id``.

    ``event.*`` triggers carry no ``to:`` — an event entity's state is the
    press timestamp, so its press kind is matched on the ``event_type``
    state attribute instead (presses.is_event_entity owns the rule) — and
    every press of one event entity SHARES a single trigger: duplicate bare
    triggers would each fire on every press, running every branch. A
    single-trigger demo keeps press-kind fidelity through a top-level
    ``event_type`` condition (fires, and honours the recorded kind).

    A press naming a synthesized id (in ``press_triggers``'s identity space)
    with no config anywhere cannot be built natively — the id has no entity —
    so the build REFUSES it with a re-record message rather than emit the
    dead state trigger the automation would silently never run.

    A flat build (more than one recorded trigger, at least one of which owns
    no action) runs EVERY action for EVERY trigger. That is sound for "either
    arrival → switch the desk on", but a demo that recorded both halves of a
    toggle pair in two phases (both presses, then both target states) lands
    there with ``turn_on`` and ``turn_off`` for one target: the last one
    always wins, so one press's intended state is unreachable. That shape is
    REFUSED with the re-record remedy — writing it would be the same kind of
    silently-wrong automation the dead-trigger refusal exists to prevent.
    The refusal is :class:`AmbiguousDemonstrationError` (a ``ValueError``) so
    the recorded proposal pass can step down to a model-resolved pairing
    (:func:`assemble_paired_automation`); every other caller, including the
    no-LLM direct Create, still sees the refusal unchanged.
    """
    triggers: list[dict[str, Any]] = []
    # One branch condition per recorded trigger position (paired demos only).
    branch_conditions: list[list[dict[str, Any]]] = []
    # The compiled id per recorded press position — the ambiguity fallback
    # needs to describe each recorded press even when several share one
    # trigger (event entities) or one config dedupes to one trigger (device
    # triggers).
    position_ids: list[str] = []
    # event entity -> id of the single trigger shared by all its presses.
    event_trigger_id: dict[str, str] = {}
    # distinct device-trigger config -> shared trigger id (repeat presses of
    # one button+kind must not stack duplicate triggers).
    device_trigger_id: dict[tuple[tuple[str, str], ...], str] = {}
    for position, item in enumerate(session.triggers):
        normalized = normalise_press_state(item.to_state)
        press_config = _recorded_press_config(item, press_triggers)
        if press_config is not None:
            key = tuple(sorted((str(k), str(v)) for k, v in press_config.items()))
            trigger_id = device_trigger_id.get(key)
            if trigger_id is None:
                trigger_id = f"d{len(device_trigger_id) + 1}"
                device_trigger_id[key] = trigger_id
                triggers.append({**press_config, "id": trigger_id})
            branch_conditions.append(_trigger_id_condition(trigger_id))
            position_ids.append(trigger_id)
            continue
        if is_event_entity(item.entity_id):
            if press_triggers is not None and any(
                entity_id == item.entity_id for entity_id, _kind in press_triggers
            ):
                raise ValueError(
                    f"the press of {item.entity_id} predates device-trigger capture — "
                    "press the button once more while recording is armed, so the "
                    "automation is built on the trigger that actually fires it"
                )
            trigger_id = event_trigger_id.get(item.entity_id)
            if trigger_id is None:
                trigger_id = f"t{position + 1}"
                event_trigger_id[item.entity_id] = trigger_id
                triggers.append(
                    {
                        "platform": "state",
                        "entity_id": item.entity_id,
                        "id": trigger_id,
                    }
                )
            if normalized != ANY_CHANGE:
                branch_conditions.append(_event_type_condition(normalized))
            else:
                branch_conditions.append(_trigger_id_condition(trigger_id))
            position_ids.append(trigger_id)
            continue
        trigger: dict[str, Any] = {
            "platform": "state",
            "entity_id": item.entity_id,
            "id": f"t{position + 1}",  # choose() branches on trigger.id
        }
        if normalized != ANY_CHANGE:  # a press/timestamp = any-change, no `to`
            trigger["to"] = normalized
        triggers.append(trigger)
        if normalized != ANY_CHANGE:
            branch_conditions.append(
                [
                    {
                        "condition": "state",
                        "entity_id": item.entity_id,
                        "state": normalized,
                    }
                ]
            )
        else:
            branch_conditions.append(_trigger_id_condition(f"t{position + 1}"))
        position_ids.append(f"t{position + 1}")
    if not triggers:
        raise ValueError("no triggers captured")

    def _action_entry(item: RecordedItem) -> dict[str, Any] | None:
        action = state_to_action(item.entity_id, item.to_state)
        if action is None:
            return None
        return action_to_script_call(action)

    buckets: list[list[dict[str, Any]]] = [[] for _ in session.triggers]
    ordered: list[dict[str, Any]] = []
    for item in session.actions:
        entry = _action_entry(item)
        if entry is None:
            continue
        ordered.append(entry)
        index = 0
        for i, trigger_item in enumerate(session.triggers):
            if item.at >= trigger_item.at:
                index = i
        buckets[index].append(entry)

    paired = len(session.triggers) > 1 and all(buckets)
    if paired:
        branches = [
            {"conditions": branch_conditions[position], "sequence": bucket}
            for position, bucket in enumerate(buckets)
        ]
        return {"triggers": triggers, "actions": [{"choose": branches}], "mode": "single"}

    actions: list[dict[str, Any]] = []
    for bucket in buckets:
        actions.extend(bucket)
    if not actions and require_actions:
        raise ValueError(
            "no actions that can be replayed — record a controllable change "
            "(or describe one in the notes)"
        )
    if (conflict := flat_toggle_conflict(session.triggers, actions)) is not None:
        raise AmbiguousDemonstrationError(
            f"this demonstration recorded both halves of a toggle pair but not "
            f"which press each answers ({conflict}) — every press would run "
            "both, so the last one always wins. Re-record it with each action "
            "straight after the press it answers.",
            triggers=triggers,
            branch_conditions=branch_conditions,
            actions=ordered,
            positions=position_ids,
        )
    config: dict[str, Any] = {"triggers": triggers, "actions": actions}
    if len(session.triggers) == 1:
        # One typed press on an event entity: keep the press-kind fidelity
        # where it actually fires — a top-level event_type condition (the
        # bare trigger catches the press; the condition honours its kind).
        # A device-trigger compile needs none: its subtype filter IS the kind.
        only = session.triggers[0]
        kind = normalise_press_state(only.to_state)
        if (
            _recorded_press_config(only, press_triggers) is None
            and is_event_entity(only.entity_id)
            and kind != ANY_CHANGE
        ):
            config["conditions"] = _event_type_condition(kind)
    config["mode"] = "single"
    return config


# States whose replay needs a per-domain service name (everything else maps to
# turn_on/turn_off). The direct (no-LLM) save handles only what can be derived
# mechanically; anything fancier is the Propose button's job.
_DOMAIN_STATE_SERVICES: dict[str, dict[str, str]] = {
    "cover": {"open": "open_cover", "closed": "close_cover"},
    "lock": {"locked": "lock", "unlocked": "unlock"},
    "media_player": {
        "playing": "media_play",
        "paused": "media_pause",
        "idle": "media_pause",
        "standby": "turn_standby",
    },
}


def state_to_action(entity_id: str, to_state: str) -> BehaviourAction | None:
    """Best mechanical service call to bring entity_id to to_state (None if none)."""
    domain = entity_id.partition(".")[0]
    if domain in SENSING_DOMAINS:
        # No service can push a sensor back to a value — even an on/off
        # binary state (binary_sensor.turn_on does not exist). Guards
        # sessions recorded before action capture learned to skip these.
        return None
    if domain == "input_button":
        # A helper button's state is the press time: replaying it means pressing.
        return BehaviourAction(domain=domain, service="press", entity_id=entity_id)
    service = _DOMAIN_STATE_SERVICES.get(domain, {}).get(to_state)
    if service is None:
        service = {"on": "turn_on", "off": "turn_off"}.get(to_state)
    if service is None:
        return None
    return BehaviourAction(domain=domain, service=service, entity_id=entity_id)
