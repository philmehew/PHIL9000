"""Support audit: does a discovered pattern actually appear in the history? (E5).

The nightly lets the LLM *hallucinate* a pattern that the recorded history does
not contain — a phantom. This module is the deterministic gate that kills them:
it replays a pattern's step sequence over the same ``events_by_entity`` map the
analysis digest is built from (no new recorder queries), and turns the result
into an audited support count the card shows ("seen 21 times in the last 7
days"). A discovered pattern the replay finds zero times is dropped; a stored
candidate that stops recurring ages out (``empty_runs``, dismissed after
:data:`AGING_DISMISS_RUNS` empty nights).

The matcher is a *checker*, not a runtime: nothing here fires anything. It is
carried forward from the retired detection engine (``detect.py``) — same
sequence, gap, day-of-week and time-window semantics — so a pattern is judged
by exactly the rules Home Assistant's own automation will later enforce. Only
learned discovery is audited; a recorded demonstration is real evidence, so it
skips the audit (the caller decides which rows to pass in).

No Home Assistant imports, fully deterministic, unit-testable with a synthetic
history map.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from statistics import median

from .models import Behaviour, BehaviourStatus, BehaviourStep, NativeAutomationRecord, Observation

# How many consecutive nightly audits with zero support before a stored
# candidate auto-dismisses with "stopped happening". A 7-day rolling history
# means this is really ~a week-plus of absence, so a genuine weekly rhythm is
# never aged out mid-gap.
AGING_DISMISS_RUNS = 3

# Pad added to each side of the observed first-step times when rewriting a
# pattern's declared time window onto the audited cluster (mirrors the ±45
# minute tolerance the analysis prompt asks the model for).
CLUSTER_PAD_MINUTES = 45


@dataclass(frozen=True)
class Support:
    """What replaying a pattern over history found.

    Attributes:
        occurrences: how many times the full step sequence completed.
        median_gap_seconds: median first-to-last span across the matched chains
            (``None`` when no multi-step chain matched — a one-step pattern has
            no gap, an unmatched one has no data).
        first_times: time-of-day (UTC) of each match's first step, sorted — the
            shape of the rhythm, used to audit and rewrite the declared window.
    """

    occurrences: int
    median_gap_seconds: float | None
    first_times: tuple[time, ...] = field(default_factory=tuple)

    def covers(self, start: time | None, end: time | None) -> int:
        """How many matched chains start inside the window ``[start, end]``."""
        if start is None or end is None:
            return self.occurrences
        return sum(1 for moment in self.first_times if _in_time_window(moment, start, end))

    def cluster_window(self, pad_minutes: int = CLUSTER_PAD_MINUTES) -> tuple[time, time] | None:
        """Tightest minute-level window around the observed first-step times.

        Returns ``None`` with no matches. The window does not wrap midnight — a
        rhythm straddling midnight keeps its declared window (audited but not
        rewritten), which is the safe v1 behaviour rather than guessing a wrap.
        """
        if not self.first_times:
            return None
        pad = timedelta(minutes=pad_minutes)
        earliest = min(self.first_times)
        latest = max(self.first_times)
        return (_shift(earliest, -pad), _shift(latest, pad))


def _in_time_window(moment: time, start: time | None, end: time | None) -> bool:
    """True if ``moment`` is inside [start, end]; wraps midnight if start > end.

    THE midnight rule for the integration (review #5 hm asked for one,
    documented): a window whose start is after its end IS an overnight
    window and matches across midnight (22:00–06:00 holds both 23:30 and
    02:00) — here in the audit, and in the compiled HA time condition,
    which follows Home Assistant's own reading of after/before pairs. The
    one deliberate exception is cluster_window(): it derives windows from
    observed first-steps and must not invent one across midnight, so it
    clamps at the day edges instead of wrapping (see its docstring).
    """
    if start is None or end is None:
        return True
    if start <= end:
        return start <= moment <= end
    return moment >= start or moment <= end  # e.g. 22:00–06:00


def _shift(moment: time, delta: timedelta) -> time:
    """Shift a time-of-day by ``delta``, clamping at the day edges (no wrap)."""
    base = datetime(2000, 1, 1, moment.hour, moment.minute, moment.second) + delta
    if base.date() < datetime(2000, 1, 1).date():
        return time(0, 0)
    if base.date() > datetime(2000, 1, 1).date():
        return time(23, 59)
    return base.time()


def _utc(moment: datetime) -> datetime:
    """The moment in UTC.

    The history's timestamps are UTC-aware at every source (state machine's
    ``last_changed``, the event bus's ``time_fired``, the recorder), so this
    conversion is exact — but the weekday and window semantics below are
    DECLARED UTC (the prompt, the digest and Behaviour.time_start/end all
    say so), so every comparison normalises through it instead of trusting
    the incoming offset. A stray non-UTC-aware row is then judged by its UTC
    time of day like every other row, rather than silently comparing local
    wall-clock against a UTC window.
    """
    return moment.astimezone(UTC)


def _step_matches(step: BehaviourStep, observation: Observation) -> bool:
    if observation.entity_id != step.entity_id:
        return False
    # "*" is the any-change step (sensors, input_button helpers) — see detect.py.
    return step.to_state == "*" or observation.new_state == step.to_state


def _stream(
    step_entities: set[str], history: Mapping[str, Sequence[tuple[datetime, str]]]
) -> list[Observation]:
    """Merge the per-entity history for the pattern's entities into one
    chronological event stream (the recorder hands rows ascending already)."""
    events: list[Observation] = []
    for entity_id in step_entities:
        for moment, state in history.get(entity_id, ()):
            events.append(Observation(entity_id=entity_id, new_state=state, timestamp=moment))
    events.sort(key=lambda o: o.timestamp)
    return events


def _confidence(occurrences: int) -> float:
    """Confidence grows with audited support, never reaching 1.0 (matches the
    retired engine's curve so a re-audit is consistent with past values)."""
    return min(1.0, 1.0 - (1.0 / (occurrences + 1)))


def _replay_chains(
    steps: Sequence[BehaviourStep],
    weekdays: set[int],
    time_start: time | None,
    time_end: time | None,
    history: Mapping[str, Sequence[tuple[datetime, str]]],
) -> list[list[Observation]]:
    """Replay the history through the step sequence, returning every completed
    chain (each a list of the matched Observations).

    A faithful batch port of the retired engine's matcher: the first step opens
    a chain subject to day-of-week and time-window; each later step must arrive
    within its ``max_gap_seconds``; a matched entity taking a different state,
    or a fresh first-step event, restarts. Completions are non-overlapping (a
    completed chain is cleared before the next event is considered), so a
    daily rhythm over a week counts once per day.
    """
    if not steps:
        return []
    first = steps[0]
    events = _stream({step.entity_id for step in steps}, history)

    def opens(observation: Observation) -> bool:
        if not _step_matches(first, observation):
            return False
        moment = _utc(observation.timestamp)
        if weekdays and moment.isoweekday() not in weekdays:
            return False
        return _in_time_window(moment.time(), time_start, time_end)

    chains: list[list[Observation]] = []
    partial: list[Observation] = []

    def start(observation: Observation) -> None:
        # Open (or, for a one-step pattern, immediately complete) a chain.
        nonlocal partial
        if not opens(observation):
            partial = []
            return
        partial = [observation]
        if len(steps) == 1:
            chains.append(partial)
            partial = []

    for observation in events:
        if not partial:
            start(observation)
            continue
        next_index = len(partial)
        if next_index >= len(steps):  # defensive: a full chain always completes
            partial = []
            start(observation)
            continue
        step = steps[next_index]

        # A fresh first-step event while a chain is open (a stale chain started
        # too early): drop it and restart here.
        if (
            observation.entity_id == first.entity_id
            and observation.entity_id != step.entity_id
            and _step_matches(first, observation)
        ):
            start(observation)
            continue

        # A previously-matched entity took a different state: chain broken.
        if (
            observation.entity_id != step.entity_id
            and observation.entity_id in {p.entity_id for p in partial}
            and observation.new_state
            != next(p.new_state for p in partial if p.entity_id == observation.entity_id)
        ):
            partial = []
            continue

        if observation.entity_id == step.entity_id:
            if not _step_matches(step, observation):
                # Wrong state for the next step: broken, but this event may
                # legitimately start a fresh chain (e.g. a=on → a=off, repeat).
                start(observation)
                continue
            gap = (observation.timestamp - partial[-1].timestamp).total_seconds()
            if gap < 0:
                partial = []
                continue
            if gap > step.max_gap_seconds:
                # Too slow: broken, but it may start a fresh chain.
                start(observation)
                continue
            partial.append(observation)
            if len(partial) == len(steps):
                chains.append(partial)
                partial = []
    return chains


def replay(
    steps: Sequence[BehaviourStep],
    weekdays: set[int],
    time_start: time | None,
    time_end: time | None,
    history: Mapping[str, Sequence[tuple[datetime, str]]],
) -> Support:
    """Audit a pattern definition against recorded history (see module doc)."""
    chains = _replay_chains(steps, weekdays, time_start, time_end, history)
    spans = [
        (chain[-1].timestamp - chain[0].timestamp).total_seconds()
        for chain in chains
        if len(chain) > 1
    ]
    first_times = tuple(sorted(_utc(chain[0].timestamp).time() for chain in chains))
    return Support(
        occurrences=len(chains),
        median_gap_seconds=median(spans) if spans else None,
        first_times=first_times,
    )


@dataclass
class Audit:
    """The decisions one nightly audit pass reached.

    The audit mutates the passed-in :class:`Behaviour` rows in place
    (``occurrences``/``confidence``, ``empty_runs``, an auto-dismiss's status,
    an under-covered row's rewritten window); this object reports what to do
    about them and what to say. The caller owns persistence.
    """

    accepted_new: list[Behaviour]
    dropped_new: list[tuple[str, str]]  # (name, reason) — phantoms
    dismissed: list[Behaviour]  # stored candidates aged out this run
    log: list[str]
    changed: bool  # any stored row's persisted fields moved (aging, refresh, rewrite)


def audit(
    *,
    fresh: Sequence[Behaviour],
    stored_candidates: Sequence[Behaviour],
    history: Mapping[str, Sequence[tuple[datetime, str]]],
    window_days: int,
    aging_limit: int = AGING_DISMISS_RUNS,
) -> Audit:
    """Judge newly-discovered patterns and age stored candidates (E5/E6).

    Args:
        fresh: candidates proposed this run (never seen before).
        stored_candidates: candidate rows already persisted (including any
            refined this run — they are the same objects).
        history: the ``events_by_entity`` map from the analysis run.
        window_days: the analysis window, for the "seen N times in the last M
            days" phrasing carried into the log lines.
        aging_limit: empty nights before a stored candidate dismisses.

    Fresh patterns are all-or-nothing: a phantom (zero support) is dropped so it
    never reaches the panel. Stored candidates age instead — one empty night is
    not proof a routine stopped — until ``aging_limit`` empties dismiss them.
    Both get their ``occurrences``/``confidence`` set to the audited value, and a
    declared window covering under half the matches is rewritten to the cluster.
    """
    accepted: list[Behaviour] = []
    dropped: list[tuple[str, str]] = []
    dismissed: list[Behaviour] = []
    log: list[str] = []
    changed = False

    for behaviour in fresh:
        # Support is judged on the step sequence alone, ignoring the LLM's
        # guessed weekdays/window: the question is "does this chain of changes
        # actually recur?", not "does it recur in the box the model drew?". A
        # phantom is a sequence the history never shows at all.
        support = replay(behaviour.steps, set(), None, None, history)
        if support.occurrences == 0:
            dropped.append(
                (
                    behaviour.name,
                    f"not in the recorded history (seen 0 times in the last {window_days} days)",
                )
            )
            continue
        _apply_support(behaviour, support, log)
        accepted.append(behaviour)

    for behaviour in stored_candidates:
        before = (
            behaviour.occurrences,
            round(behaviour.confidence, 3),
            behaviour.empty_runs,
            behaviour.time_start,
            behaviour.time_end,
        )
        support = replay(behaviour.steps, set(), None, None, history)
        if support.occurrences == 0:
            behaviour.empty_runs += 1
            if behaviour.empty_runs >= aging_limit:
                behaviour.status = BehaviourStatus.DISMISSED
                dismissed.append(behaviour)
                log.append(
                    f"Aged out “{behaviour.name}”: no support for {behaviour.empty_runs} "
                    "nights in a row — stopped happening"
                )
            else:
                log.append(
                    f"“{behaviour.name}”: no support this night "
                    f"(empty run {behaviour.empty_runs}/{aging_limit}) — kept"
                )
            changed = True
            continue
        if behaviour.empty_runs:
            log.append(f"“{behaviour.name}” is recurring again — reset its empty-run counter")
        behaviour.empty_runs = 0
        _apply_support(behaviour, support, log)
        after = (
            behaviour.occurrences,
            round(behaviour.confidence, 3),
            behaviour.empty_runs,
            behaviour.time_start,
            behaviour.time_end,
        )
        if after != before:
            changed = True

    return Audit(
        accepted_new=accepted,
        dropped_new=dropped,
        dismissed=dismissed,
        log=log,
        changed=changed or bool(accepted),
    )


def _apply_support(behaviour: Behaviour, support: Support, log: list[str]) -> None:
    """Record audited support on a pattern and sharpen its window if needed."""
    behaviour.occurrences = support.occurrences
    behaviour.confidence = _confidence(support.occurrences)
    if behaviour.time_start is not None and behaviour.time_end is not None:
        inside = support.covers(behaviour.time_start, behaviour.time_end)
        if inside * 2 < support.occurrences:  # window covers under half the chains
            cluster = support.cluster_window()
            if cluster is not None:
                behaviour.time_start, behaviour.time_end = cluster
                log.append(
                    f"Rewrote “{behaviour.name}”'s window to the audited cluster "
                    f"({cluster[0].strftime('%H:%M')}–{cluster[1].strftime('%H:%M')}): "
                    f"only {inside} of {support.occurrences} matched the old window"
                )


# A created automation is worth nudging about only when it is clearly missing
# runs: at least this many supported chains, and it fired on less than half of
# them (with a gap of at least 2). Biased conservative — ``hits`` is lifetime
# while support is the recent window, so a healthy automation rarely trips this.
_MIN_SUPPORT_TO_NUDGE = 2
_MIN_MISSED_RUNS = 2


def created_feedback(
    created: Sequence[NativeAutomationRecord],
    history: Mapping[str, Sequence[tuple[datetime, str]]],
    window_days: int,
) -> list[tuple[NativeAutomationRecord, str]]:
    """Compare each learned automation's live hits with a fresh replay (E6).

    Reconstructs the pattern from ``demo["pattern"]`` (stored at Create), replays
    it over the current history, and where Home Assistant has fired on clearly
    fewer chains than the history supports, returns a "seen N× … but fired M —
    press Refine" note for that row. Every pattern-origin row is returned with
    its *current* note (``""`` when healthy) so the caller can also clear a
    stale one. This only advises — it never edits a live automation.
    """
    out: list[tuple[NativeAutomationRecord, str]] = []
    for record in created:
        pattern = (record.demo or {}).get("pattern")
        if not isinstance(pattern, dict):
            continue  # not a learned/converted pattern row
        try:
            behaviour = Behaviour.from_dict(pattern)
        except (KeyError, ValueError, TypeError):
            continue  # malformed legacy evidence — nothing to compare
        support = replay(behaviour.steps, set(), None, None, history)
        missed = support.occurrences - record.hits
        if (
            support.occurrences >= _MIN_SUPPORT_TO_NUDGE
            and missed >= _MIN_MISSED_RUNS
            and missed * 2 >= support.occurrences
        ):
            note = (
                f"seen {support.occurrences}× in the last {window_days} days but fired "
                f"{record.hits} — Home Assistant may be missing runs; press Refine"
            )
        else:
            note = ""
        out.append((record, note))
    return out
