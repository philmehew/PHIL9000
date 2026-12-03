"""Domain models for PHIL9000 behaviours, patterns, and observations.

Pure Python — no Home Assistant imports. Everything is UI-agnostic data that
can be serialised to/from YAML (see yaml_store.py).

One term per concept, across code and prose:

- **pattern** — the evidence shape (triggers, windows, dedup key);
- **candidate** — a stored row awaiting review (``Behaviour`` whose status
  is CANDIDATE);
- **automation** — a created native row (``NativeAutomationRecord``) that
  Home Assistant runs;
- **proposal** — the draft parked on the recording session, waiting for
  Create;
- **origin** — recorded | learned; persisted under the
  ``source`` key (the key name is a stored-format fact, not vocabulary).
  The ``converted`` tag of the startup-conversion era (retired v0.19.0)
  loads back as ``learned`` — that conversion's rows came from learned
  behaviours — and self-heals on the next save (v0.20.1 diet).

Id shapes are likewise a persisted-format contract: a ``Behaviour`` id is a
bare 12-char hex (minted in ``__post_init__``), while a demonstrated
automation id is ``BEHAVIOUR_ID_PREFIX`` + 12-char hex — the "rec-" prefix
doubles as legacy-origin detection on the panel. The two shapes stay
distinct; never "unify" them.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from enum import StrEnum
from typing import Any

from .const import DEFAULT_STEP_GAP_SECONDS


def ensure_utc(value: datetime) -> datetime:
    """Return ``value`` timezone-aware in UTC.

    Serialised timestamps carry an offset, but hand-edited or legacy rows may
    not. Treating a naive datetime as UTC (rather than letting a later
    ``astimezone`` / aware-vs-naive comparison raise) is safe because PHIL9000
    stores and reasons in UTC throughout.
    """
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def parse_weekdays(value: object) -> set[int]:
    """Dependable ISO weekday ids (Mon=1 … Sun=7) out of any loose list.

    One rule for the 1<=day<=7 coercion: ints pass (bools do not — True is secretly Monday and
    nobody means that), numeric strings pass (models quote "5"), floats and
    everything else are dropped. Out-of-range ids must be dropped, never
    clamped: a hand-edited 0 indexed "sun" off-by-one in the old compiler.
    """
    days: set[int] = set()
    if not isinstance(value, (list, tuple, set)):
        return days
    for day in value:
        if isinstance(day, bool):
            continue
        number: int | None = None
        if isinstance(day, int):
            number = day
        elif isinstance(day, str):
            try:
                number = int(day.strip())
            except ValueError:
                number = None
        if number is not None and 1 <= number <= 7:
            days.add(number)
    return days


def parse_time_or_none(value: object) -> time | None:
    """Parse an ISO ``HH:MM[:SS]`` string, or None when absent/unreadable.

    One malformed field must not take down a store load or a parse: a schedule
    bound is optional, so an unparseable one is dropped (the behaviour runs
    unbounded) instead of raising. The single parser shared by the store load
    and both LLM-reply paths.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return time.fromisoformat(value.strip())
    except ValueError:
        return None


class BehaviourStatus(StrEnum):
    """Lifecycle of a learned behaviour.

    Only CONFIRMED behaviours are ever executed. Candidates are learning;
    dismissed ones are ignored (kept for the record so the LLM analyser can
    avoid re-proposing them).
    """

    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


@dataclass(frozen=True, slots=True)
class Observation:
    """A timestamped entity state change (e.g. office presence → off at 17:30).

    Attributes are deliberately not carried: nothing consumes them, and
    copying a full attribute dict per event bloated memory, the detection
    event payloads and last-detection evidence for no gain.
    """

    entity_id: str
    new_state: str
    timestamp: datetime
    old_state: str | None = None


@dataclass(slots=True)
class BehaviourStep:
    """One step in a behaviour's sequence of state changes.

    The first step has no gap constraint; each subsequent step must occur
    within `max_gap_seconds` of the previous step's timestamp.
    """

    entity_id: str
    to_state: str
    max_gap_seconds: int = DEFAULT_STEP_GAP_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "to_state": self.to_state,
            "max_gap_seconds": self.max_gap_seconds,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BehaviourStep:
        return cls(
            entity_id=data["entity_id"],
            to_state=data["to_state"],
            max_gap_seconds=int(data.get("max_gap_seconds", DEFAULT_STEP_GAP_SECONDS)),
        )


@dataclass(slots=True)
class BehaviourAction:
    """A single Home Assistant service call to run when a behaviour is detected.

    Modelled as a list on Behaviour from day one so action sequences can be
    added later without a schema change (MVP executes each entry in order).
    """

    domain: str
    service: str
    entity_id: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "service": self.service,
            "entity_id": self.entity_id,
            "data": self.data,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BehaviourAction:
        return cls(
            domain=data["domain"],
            service=data["service"],
            entity_id=data["entity_id"],
            data=dict(data.get("data", {})),
        )


def action_to_script_call(action: BehaviourAction) -> dict[str, Any]:
    """One action → an HA script-action dict (``{action, target?, data?}``).

    The single serialization both compile paths emit (``pattern_native`` and
    the recording direct-build), so the two can never drift in the shape of an
    action they hand to Home Assistant.
    """
    call: dict[str, Any] = {"action": f"{action.domain}.{action.service}"}
    if action.entity_id:
        call["target"] = {"entity_id": action.entity_id}
    if action.data:
        call["data"] = dict(action.data)
    return call


@dataclass(slots=True)
class Behaviour:
    """A learned household behaviour (e.g. 'end of work day').

    Attributes:
        steps: ordered sequence of state changes that constitute the behaviour.
        weekdays: ISO weekday numbers that must match (1=Mon ... 7=Sun).
            Empty means every day.
        time_start / time_end: window in which the *first* step must occur.
            None means any time. If start > end the window wraps midnight.
        confidence: 0.0–1.0, grows as occurrences are observed. Never
            auto-promotes to CONFIRMED — only the user confirms.
        occurrences: how many times the step sequence has been observed.
    """

    id: str
    name: str
    description: str = ""
    steps: list[BehaviourStep] = field(default_factory=list)
    actions: list[BehaviourAction] = field(default_factory=list)
    weekdays: set[int] = field(default_factory=set)
    time_start: time | None = None
    time_end: time | None = None
    confidence: float = 0.0
    occurrences: int = 0
    status: BehaviourStatus = BehaviourStatus.CANDIDATE
    # Set when the user renames the behaviour in the panel: LLM refinements
    # must then leave the name alone.
    custom_name: bool = False
    # When the behaviour was first proposed/created (ISO string; proposals
    # list newest first). None for stores written before this field.
    created_at: str | None = None
    # The compiled, validated automation draft the nightly stores with a
    # candidate (unified proposal pipeline D12): the review card shows what
    # Create will build, and Create creates this draft. Not part of the
    # pattern signature; rows without one (legacy, or a nightly that has not
    # run since the field shipped) fall back to compiling on demand.
    draft: dict[str, Any] | None = None
    # Who authored that draft: "llm", "deterministic", or
    # "deterministic (fallback)" when an LLM pass was rejected and the build
    # fell back to the pattern directly — never silent, the card shows it
    # (unified pipeline E3). None when there is no draft, or one authored
    # before the field shipped.
    draft_authored_by: str | None = None
    # User notes added before proposing an automation from this pattern — the
    # learned counterpart of the recording notes box. Fed to the authoring
    # model alongside the pattern (unified pipeline E4); never part of the
    # signature or dedup.
    notes: str = ""
    # Consecutive nightly audits that found zero support (unified pipeline E6).
    # A stored candidate with a live rhythm resets it to 0 whenever the replay
    # matches again; at AGING_DISMISS_RUNS it auto-dismisses ("stopped
    # happening"). Never part of the signature.
    empty_runs: int = 0

    def __post_init__(self) -> None:
        if not self.id:
            self.id = uuid.uuid4().hex[:12]
        if isinstance(self.status, str):
            self.status = BehaviourStatus(self.status)

    # -- serialisation -------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "steps": [s.to_dict() for s in self.steps],
            "actions": [a.to_dict() for a in self.actions],
            "weekdays": sorted(self.weekdays),
            "time_start": self.time_start.isoformat() if self.time_start else None,
            "time_end": self.time_end.isoformat() if self.time_end else None,
            "confidence": round(self.confidence, 3),
            "occurrences": self.occurrences,
            "status": self.status.value,
            "custom_name": self.custom_name,
            "created_at": self.created_at,
            "draft": self.draft,
            "draft_authored_by": self.draft_authored_by,
            "notes": self.notes,
            "empty_runs": self.empty_runs,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Behaviour:
        # Weekday ids are ISO 1..7 (Mon..Sun). Coerce on load so a hand-edited
        # 0 or 8 cannot make pattern_native index off-by-one (0 → "sun", 8 →
        # IndexError): invalid entries are dropped, the behaviour then just
        # fires any day.
        weekdays = parse_weekdays(data.get("weekdays"))
        return cls(
            id=data["id"],
            name=data["name"],
            description=data.get("description", ""),
            steps=[BehaviourStep.from_dict(s) for s in data.get("steps", [])],
            actions=[BehaviourAction.from_dict(a) for a in data.get("actions", [])],
            weekdays=weekdays,
            time_start=parse_time_or_none(data.get("time_start")),
            time_end=parse_time_or_none(data.get("time_end")),
            confidence=float(data.get("confidence", 0.0)),
            occurrences=int(data.get("occurrences", 0)),
            status=BehaviourStatus(data.get("status", BehaviourStatus.CANDIDATE.value)),
            custom_name=bool(data.get("custom_name", False)),
            created_at=str(data["created_at"]) if data.get("created_at") else None,
            draft=(copy.deepcopy(data["draft"]) if isinstance(data.get("draft"), dict) else None),
            draft_authored_by=(
                str(data["draft_authored_by"]) if data.get("draft_authored_by") else None
            ),
            notes=str(data.get("notes", "")),
            empty_runs=int(data.get("empty_runs", 0)),
        )


@dataclass(slots=True)
class NativeAutomationRecord:
    """The registry row for an automation PHIL9000 created natively in HA.

    PHIL9000 is the origin (it wrote the automation through HA's config
    machinery), but HA owns the runtime: the ``id`` doubles as the HA
    automation id, and enabled/disabled/last-fired state lives in HA. This
    record is the panel's "description and shortcut" — demo evidence for
    future refines plus what the demonstration was.

    The YAML is deliberately NOT stored: the source of truth is HA's
    automations.yaml, which refine reads live and the panel links to (rows
    written before that rule still carry a ``config`` key — from_dict
    ignores it). ``demo`` is the teaching evidence.
    """

    id: str
    name: str
    description: str = ""
    demo: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None
    # Times Home Assistant has run the automation since PHIL9000 created it
    # (counted from the automation_triggered bus events, so it only knows
    # what happened while HA was watching).
    hits: int = 0
    # Where the automation came from: "recorded" (taught by demonstration)
    # or "learned" (a nightly candidate the user created; since the v0.20.1
    # diet this also absorbs the v0.18.x "converted" tag at load time).
    # The panel tabs split on it; rows written before the field exists read
    # as recorded.
    source: str = "recorded"
    # E6 created-row feedback: set by the nightly when a learned automation's
    # live hit count lags its audited support badly ("seen 6× … but fired 0").
    # Shown on the card as a nudge to Refine; cleared once hits catch up. Never
    # auto-edits the live automation — the user decides. "" when nothing to flag.
    feedback: str = ""

    @property
    def demo_dict(self) -> dict[str, Any]:
        """The safe-read form of ``demo``: always a dict, never None.

        The guard rule encoded in code — callers
        should use this instead of ``record.demo or {}`` so the
        empty-default invariant lives in exactly one place.
        """
        return self.demo or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "native",
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "demo": self.demo,
            "created_at": self.created_at,
            "hits": self.hits,
            "source": self.source,
            "feedback": self.feedback,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NativeAutomationRecord:
        if data.get("type") != "native":
            raise ValueError("not a native automation record")
        return cls(
            id=data["id"],
            name=data["name"],
            description=data.get("description", ""),
            # Deep copies, not shallow dict() ones: nested demo trigger dicts
            # must not alias the parsed YAML, or an in-place mutator (the
            # validator's normalisation, future fixes) would corrupt the
            # stored record behind the loader's back. The legacy ``config``
            # key is simply ignored — HA's file is the truth now.
            demo=copy.deepcopy(data.get("demo") or {}),
            created_at=data.get("created_at"),
            hits=int(data.get("hits") or 0),
            # v0.20.1 diet: the converted origin is retired. Rows tagged
            # through v0.18.x came from learned behaviours, so they read
            # back as learned — one normalisation here lets the panel and
            # every filter know only two origins; the row self-heals on
            # its next save.
            source=(
                "learned"
                if str(data.get("source") or "") == "converted"
                else str(data.get("source") or "recorded")
            ),
            feedback=str(data.get("feedback") or ""),
        )


# -- one proposal pipeline (docs/unified-proposal-pipeline.md) -----------------


@dataclass(slots=True)
class PatternEvidence:
    """The shared evidence behind any proposal, whatever discovered it.

    A recorded demonstration and a nightly-learned pattern are different
    *derivations* but they justify a proposal for the same kind of reason — a
    set of triggers, the actions to replay, and an optional schedule — so they
    fill one schema. It is a superset, not a lowest-common-denominator: each
    origin fills what it has (a learned pattern carries an audited
    ``occurrences`` and a schedule; a demonstration usually carries free-text
    ``notes`` and no inferred schedule), and the shared pipeline reads only the
    common keys. Extend it as dedup needs grow; never branch per origin.

    This is the *review / dedup / LLM-context* view. The deterministic build
    keeps two richer sources (``compile_behaviour`` reads the sequence,
    ``direct_native_automation`` reads the raw capture buckets), so evidence is
    deliberately not the compiler input — see the plan, decision E3.
    """

    origin: str  # "recorded" | "learned"
    triggers: list[BehaviourStep] = field(default_factory=list)
    actions: list[BehaviourAction] = field(default_factory=list)
    weekdays: set[int] = field(default_factory=set)
    time_start: time | None = None
    time_end: time | None = None
    occurrences: int = 0  # audited support count (learned); 0 for a demo
    notes: str = ""  # demonstration notes / LLM description
    created_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "triggers": [s.to_dict() for s in self.triggers],
            "actions": [a.to_dict() for a in self.actions],
            "weekdays": sorted(self.weekdays),
            "time_start": self.time_start.isoformat() if self.time_start else None,
            "time_end": self.time_end.isoformat() if self.time_end else None,
            "occurrences": self.occurrences,
            "notes": self.notes,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatternEvidence:
        # Same tolerance policy as Behaviour.from_dict (see its comment): a
        # hand-edited out-of-range weekday is dropped and an unreadable time
        # bound means unbounded, rather than raising over the row.
        return cls(
            origin=str(data.get("origin") or "learned"),
            triggers=[BehaviourStep.from_dict(s) for s in data.get("triggers", [])],
            actions=[BehaviourAction.from_dict(a) for a in data.get("actions", [])],
            weekdays=parse_weekdays(data.get("weekdays")),
            time_start=parse_time_or_none(data.get("time_start")),
            time_end=parse_time_or_none(data.get("time_end")),
            occurrences=int(data.get("occurrences", 0)),
            notes=str(data.get("notes", "")),
            created_at=str(data["created_at"]) if data.get("created_at") else None,
        )
