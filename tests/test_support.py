"""Pure tests for the support audit (E5/E6) — no Home Assistant harness.

The audit is deterministic Python over a synthetic ``events_by_entity`` map
(``entity_id -> [(timestamp, state), ...]`` ascending), so these exercise the
exact matcher and aging policy directly, mirroring the retired engine's cases.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

from custom_components.phil9000.models import (
    Behaviour,
    BehaviourStatus,
    BehaviourStep,
    NativeAutomationRecord,
)
from custom_components.phil9000.seed import end_of_work_day
from custom_components.phil9000.support import (
    AGING_DISMISS_RUNS,
    Support,
    audit,
    created_feedback,
    replay,
)
from tests.helpers import KITCHEN, OFFICE

MON = datetime(2026, 11, 23, tzinfo=UTC)  # a Monday (isoweekday 1)
TUE = datetime(2026, 11, 24, tzinfo=UTC)
WED = datetime(2026, 11, 25, tzinfo=UTC)


def _steps(*pairs: tuple[str, str], gap: int = 300) -> list[BehaviourStep]:
    # Every step after the first carries `gap`; the first ignores it.
    return [BehaviourStep(entity_id=e, to_state=s, max_gap_seconds=gap) for e, s in pairs]


def _handoff_history(at: datetime) -> dict[str, list[tuple[datetime, str]]]:
    return {
        OFFICE: [(at.replace(hour=8), "on"), (at.replace(hour=17, minute=30), "off")],
        KITCHEN: [(at.replace(hour=17, minute=32), "on")],
    }


class TestReplay:
    def test_counts_one_chain(self) -> None:
        support = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")), set(), None, None, _handoff_history(MON)
        )
        assert support.occurrences == 1
        assert support.median_gap_seconds == 120.0  # 17:30 -> 17:32

    def test_counts_one_per_recurring_day(self) -> None:
        history: dict[str, list[tuple[datetime, str]]] = {OFFICE: [], KITCHEN: []}
        for day in (MON, TUE, WED):
            day_hist = _handoff_history(day)
            history[OFFICE] += day_hist[OFFICE]
            history[KITCHEN] += day_hist[KITCHEN]
        support = replay(_steps((OFFICE, "off"), (KITCHEN, "on")), set(), None, None, history)
        assert support.occurrences == 3
        # first-step times all 17:30 -> a tight, non-empty cluster
        assert support.cluster_window() is not None

    def test_gap_too_long_is_no_support(self) -> None:
        history = {
            OFFICE: [(MON.replace(hour=17), "off")],
            KITCHEN: [(MON.replace(hour=20), "on")],  # 3h later
        }
        support = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on"), gap=180), set(), None, None, history
        )
        assert support.occurrences == 0
        assert support.median_gap_seconds is None
        assert support.cluster_window() is None

    def test_weekday_filter_excludes_other_days(self) -> None:
        # pattern happens on a Monday, but the behaviour says weekdays only Tue+.
        support = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")),
            {2, 3, 4, 5},
            None,
            None,
            _handoff_history(MON),
        )
        assert support.occurrences == 0

    def test_weekday_filter_keeps_matching_day(self) -> None:
        support = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")), {1}, None, None, _handoff_history(MON)
        )
        assert support.occurrences == 1

    def test_time_window_filter(self) -> None:
        outside = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")),
            set(),
            time(9),
            time(12),
            _handoff_history(MON),
        )
        assert outside.occurrences == 0  # 17:30 is outside 09:00–12:00
        inside = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")),
            set(),
            time(17),
            time(18),
            _handoff_history(MON),
        )
        assert inside.occurrences == 1

    def test_wrapping_time_window(self) -> None:
        late = datetime(2026, 11, 24, tzinfo=UTC).replace(hour=23, minute=30)  # Tue
        history = {
            OFFICE: [(late, "off")],
            KITCHEN: [(late.replace(minute=32), "on")],
        }
        support = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")), set(), time(22), time(6), history
        )
        assert support.occurrences == 1  # 23:30 is inside 22:00–06:00

    def test_non_utc_timestamps_are_compared_in_utc(self) -> None:
        """Review #4 (hm): the window and weekday semantics are declared UTC
        (prompt, digest, Behaviour.time_start/end), but the matcher read
        ``timestamp.time()``/``isoweekday()`` — the moment in the row's OWN
        offset. Real rows are always UTC-aware (state machine, bus, recorder)
        so this never bit in production, but a non-UTC row (a DST or fixed
        offset timestamp) was compared local-wall-clock against a UTC window;
        every comparison now normalises through UTC."""
        from zoneinfo import ZoneInfo

        new_york = ZoneInfo("America/New_York")  # UTC-5 in November
        # 17:30 New York = 22:30 UTC on Monday.
        at = datetime(2026, 11, 23, 17, 30, tzinfo=new_york)
        history = {
            OFFICE: [(at, "off")],
            KITCHEN: [(at + timedelta(minutes=2), "on")],
        }
        inside = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")),
            set(),
            time(22),
            time(23),
            history,
        )
        assert inside.occurrences == 1  # 22:30 UTC is inside 22:00–23:00
        assert inside.first_times == (time(22, 30),)  # not the local 17:30
        outside = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")), set(), time(17), time(18), history
        )
        assert outside.occurrences == 0  # the local wall-clock is NOT the window

        # The weekday check normalises the same way: Sun 23:30 New York is
        # Monday 04:30 UTC, so the pattern is a Monday ({1}) pattern.
        crosses = datetime(2026, 11, 22, 23, 30, tzinfo=new_york)  # Sunday local
        crossing = replay(
            _steps((OFFICE, "off"), (KITCHEN, "on")),
            {1},
            None,
            None,
            {OFFICE: [(crosses, "off")], KITCHEN: [(crosses + timedelta(minutes=2), "on")]},
        )
        assert crossing.occurrences == 1

    def test_broken_when_entity_diverges(self) -> None:
        # office off, back on, then kitchen on: the first-step entity reverted,
        # so the chain breaks before the second step.
        history = {
            OFFICE: [
                (MON.replace(hour=17, minute=30), "off"),
                (MON.replace(hour=17, minute=31), "on"),
            ],
            KITCHEN: [(MON.replace(hour=17, minute=32), "on")],
        }
        support = replay(_steps((OFFICE, "off"), (KITCHEN, "on")), set(), None, None, history)
        assert support.occurrences == 0

    def test_any_change_step_matches(self) -> None:
        history = {OFFICE: [(MON.replace(hour=17, minute=30), "off")]}
        support = replay(_steps((OFFICE, "*")), set(), None, None, history)
        assert support.occurrences == 1

    def test_no_steps_no_support(self) -> None:
        assert replay([], set(), None, None, _handoff_history(MON)).occurrences == 0


class TestSupportHelpers:
    def test_covers_window(self) -> None:
        support = Support(
            occurrences=3, median_gap_seconds=None, first_times=(time(8), time(17), time(17))
        )
        assert support.covers(time(17), time(18)) == 2
        assert support.covers(None, None) == 3  # open window covers all

    def test_cluster_window_pads_edges(self) -> None:
        support = Support(
            occurrences=2, median_gap_seconds=None, first_times=(time(17, 30), time(18, 0))
        )
        window = support.cluster_window(pad_minutes=45)
        assert window is not None
        start, end = window
        assert start == time(16, 45)
        assert end == time(18, 45)


class TestAuditFresh:
    def test_phantom_dropped(self) -> None:
        phantom = Behaviour(id="p", name="Phantom", steps=_steps((KITCHEN, "off"), (OFFICE, "on")))
        result = audit(
            fresh=[phantom], stored_candidates=[], history=_handoff_history(MON), window_days=7
        )
        assert result.accepted_new == []
        assert result.dropped_new == [
            ("Phantom", "not in the recorded history (seen 0 times in the last 7 days)")
        ]

    def test_supported_sets_occurrences_and_confidence(self) -> None:
        good = Behaviour(id="g", name="Handoff", steps=_steps((OFFICE, "off"), (KITCHEN, "on")))
        result = audit(
            fresh=[good], stored_candidates=[], history=_handoff_history(MON), window_days=7
        )
        assert result.accepted_new == [good]
        assert good.occurrences == 1
        assert good.confidence == 0.5  # 1 - 1/(1+1)

    def test_undercovering_window_rewritten_to_cluster(self) -> None:
        # Declared window 09:00–10:00 but the matches are all ~17:30.
        behaviour = Behaviour(
            id="w",
            name="Mis-windowed",
            steps=_steps((OFFICE, "off"), (KITCHEN, "on")),
            time_start=time(9),
            time_end=time(10),
        )
        result = audit(
            fresh=[behaviour], stored_candidates=[], history=_handoff_history(MON), window_days=7
        )
        assert result.accepted_new == [behaviour]
        assert behaviour.time_start is not None and behaviour.time_end is not None
        assert behaviour.time_start < time(17)  # rewritten around 17:30 ± pad
        assert behaviour.time_end > time(17)
        assert any("Rewrote" in line for line in result.log)


class TestAuditAging:
    def _supported(self) -> Behaviour:
        return Behaviour(
            id="c",
            name="Rhythm",
            steps=_steps((OFFICE, "off"), (KITCHEN, "on")),
        )

    def test_empty_run_increments_then_dismisses(self) -> None:
        behaviour = self._supported()
        # No support (kitchen-off→office-on never appears): age one night.
        aging_history = {KITCHEN: [(MON.replace(hour=9), "off")]}
        for run in range(AGING_DISMISS_RUNS - 1):
            result = audit(
                fresh=[], stored_candidates=[behaviour], history=aging_history, window_days=7
            )
            assert behaviour.empty_runs == run + 1
            assert result.dismissed == []
            assert behaviour.status is BehaviourStatus.CANDIDATE
        # The final empty night dismisses it.
        result = audit(
            fresh=[], stored_candidates=[behaviour], history=aging_history, window_days=7
        )
        assert behaviour.status is BehaviourStatus.DISMISSED
        assert behaviour in result.dismissed
        assert any("stopped happening" in line for line in result.log)

    def test_recurrence_resets_empty_runs(self) -> None:
        behaviour = self._supported()
        behaviour.empty_runs = 2  # on the edge of dismissal
        result = audit(
            fresh=[], stored_candidates=[behaviour], history=_handoff_history(MON), window_days=7
        )
        assert behaviour.empty_runs == 0
        assert behaviour.occurrences == 1
        assert behaviour.status is BehaviourStatus.CANDIDATE
        assert any("recurring again" in line for line in result.log)


def test_end_of_work_day_seed_is_supported_by_its_own_history() -> None:
    # The canonical demo pattern: seeded definition against its own history.
    behaviour = end_of_work_day()
    support = replay(
        behaviour.steps,
        behaviour.weekdays,
        behaviour.time_start,
        behaviour.time_end,
        _handoff_history(MON),
    )
    assert support.occurrences == 1


def _two_day_handoff() -> dict[str, list[tuple[datetime, str]]]:
    history: dict[str, list[tuple[datetime, str]]] = {OFFICE: [], KITCHEN: []}
    for day in (MON, TUE):
        day_hist = _handoff_history(day)
        history[OFFICE] += day_hist[OFFICE]
        history[KITCHEN] += day_hist[KITCHEN]
    return history


def _pattern_record(hits: int = 0, kind: str = "pattern") -> NativeAutomationRecord:
    return NativeAutomationRecord(
        id="learned-1",
        name="End of work day",
        source="learned",
        hits=hits,
        demo={"kind": kind, "pattern": end_of_work_day().to_dict()},
    )


class TestCreatedFeedback:
    def test_fired_fewer_than_supported_is_flagged(self) -> None:
        record = _pattern_record(hits=0)
        out = created_feedback([record], _two_day_handoff(), 7)
        assert out == [(record, out[0][1])]
        assert "seen 2×" in out[0][1]
        assert "fired 0" in out[0][1]
        assert "Refine" in out[0][1]

    def test_healthy_hits_clears_note(self) -> None:
        record = _pattern_record(hits=5)  # fired more than the window shows
        record.feedback = "old note"
        out = created_feedback([record], _two_day_handoff(), 7)
        assert out == [(record, "")]  # cleared

    def test_small_gap_not_flagged(self) -> None:
        # 2 supported, fired 1 → missed 1 (< 2) → healthy, no nagging.
        record = _pattern_record(hits=1)
        out = created_feedback([record], _two_day_handoff(), 7)
        assert out[0][1] == ""

    def test_non_pattern_demo_skipped(self) -> None:
        record = NativeAutomationRecord(id="r", name="Demo", demo={"kind": "recording"})
        assert created_feedback([record], _two_day_handoff(), 7) == []

    def test_malformed_pattern_demo_skipped(self) -> None:
        record = NativeAutomationRecord(
            id="m", name="Bad", demo={"kind": "pattern", "pattern": {"nope": 1}}
        )
        assert created_feedback([record], _two_day_handoff(), 7) == []
