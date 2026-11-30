"""Round-trip tests for models and the YAML behaviour and analysis-log stores."""

from datetime import time
from pathlib import Path

import pytest

from custom_components.phil9000.models import (
    Behaviour,
    BehaviourAction,
    BehaviourStatus,
    BehaviourStep,
    NativeAutomationRecord,
    PatternEvidence,
)
from custom_components.phil9000.seed import end_of_work_day
from custom_components.phil9000.yaml_store import (
    AnalysisLogStore,
    BehaviourStore,
    EventRingStore,
    NativeAutomationStore,
    RecordingStore,
)


def make_behaviour() -> Behaviour:
    return Behaviour(
        id="weekend_bake",
        name="Weekend baking",
        description="Kitchen activity on weekend mornings",
        steps=[
            BehaviourStep("binary_sensor.kitchen_presence", "on"),
            BehaviourStep("switch.oven_plug", "on", max_gap_seconds=900),
        ],
        actions=[
            BehaviourAction("tts", "speak", "tts.hal", {"message": "Baking again?"}),
        ],
        weekdays={6, 7},
        time_start=time(7, 0),
        time_end=time(12, 0),
        confidence=0.4,
        occurrences=2,
        status=BehaviourStatus.CANDIDATE,
        cooldown_seconds=7200,
    )


class TestModelRoundTrip:
    def test_to_from_dict(self) -> None:
        behaviour = make_behaviour()
        restored = Behaviour.from_dict(behaviour.to_dict())
        assert restored == behaviour

    def test_generated_id_when_empty(self) -> None:
        behaviour = Behaviour(id="", name="anon")
        assert behaviour.id
        assert len(behaviour.id) == 12

    def test_status_accepts_string(self) -> None:
        behaviour = Behaviour(id="x", name="x", status="confirmed")  # type: ignore[arg-type]
        assert behaviour.status is BehaviourStatus.CONFIRMED

    def test_from_dict_coerces_invalid_weekdays(self) -> None:
        """F7 regression: ISO weekdays are 1..7 — a hand-edited 0 (would compile
        to Sunday) or out-of-range/non-int value is dropped, not carried."""
        behaviour = Behaviour.from_dict(
            {"id": "x", "name": "x", "weekdays": [0, 3, 8, "wed", True, 7.5]}
        )
        assert behaviour.weekdays == {3}

    def test_from_dict_drops_malformed_time_bound(self) -> None:
        """F3 regression: an unreadable time_start is dropped (runs unbounded)
        rather than raising and taking down the store load."""
        behaviour = Behaviour.from_dict(
            {"id": "x", "name": "x", "time_start": "not-a-time", "time_end": "22:30:00"}
        )
        assert behaviour.time_start is None
        assert behaviour.time_end == time(22, 30)

    def test_pattern_evidence_from_dict_is_equally_tolerant(self) -> None:
        """Review #4 F7: PatternEvidence.from_dict used the raw time parser
        and an uncoerced weekday set — stricter than Behaviour.from_dict for
        the same hand-edited input, raising over the row. It now shares that
        tolerance."""
        evidence = PatternEvidence.from_dict(
            {
                "time_start": "nonsense",
                "time_end": "22:30:00",
                "weekdays": [0, 3, 8, "wed", True, 7.5],
            }
        )
        assert evidence.time_start is None
        assert evidence.time_end == time(22, 30)
        assert evidence.weekdays == {3}

    def test_loaded_rows_do_not_alias_the_parsed_yaml(self) -> None:
        """Review #4 F9: dict() copies alias NESTED structures into the
        runtime's rows, so an in-place mutator (validator normalisation,
        future fixes) could corrupt the loaded record behind the loader's
        back. Load deep-copies its dict fields."""
        from typing import Any

        raw: dict[str, Any] = {
            "id": "x",
            "name": "x",
            "draft": {"triggers": [{"platform": "state", "entity_id": "binary_sensor.a"}]},
        }
        behaviour = Behaviour.from_dict(raw)
        assert behaviour.draft is not None
        behaviour.draft["triggers"][0]["entity_id"] = "light.mutated"
        assert raw["draft"]["triggers"][0]["entity_id"] == "binary_sensor.a"

        raw_row: dict[str, Any] = {
            "type": "native",
            "id": "n1",
            "name": "n",
            "config": {
                "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.k"}}]
            },
            "demo": {"triggers": [{"entity_id": "binary_sensor.a"}]},
        }
        record = NativeAutomationRecord.from_dict(raw_row)
        record.config["actions"][0]["target"]["entity_id"] = "light.mutated"
        record.demo["triggers"].append({"entity_id": "junk"})
        assert raw_row["config"]["actions"][0]["target"]["entity_id"] == "light.k"
        assert len(raw_row["demo"]["triggers"]) == 1


class TestYamlStore:
    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        store = BehaviourStore(tmp_path / "behaviours.yaml")
        assert store.load() == []

    def test_save_and_load_roundtrip(self, tmp_path: Path) -> None:
        store = BehaviourStore(tmp_path / "sub" / "behaviours.yaml")
        behaviours = [make_behaviour(), end_of_work_day()]
        store.save(behaviours)
        assert store.load() == behaviours

    # NOTE: no upsert/remove convenience on purpose — the runtime mutates in
    # memory and saves under its lock; disk-based read-modify-write helpers
    # would bypass that lock (lost-update race), so they were removed.

    def test_duplicate_ids_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "behaviours.yaml"
        path.write_text(
            "version: 1\nbehaviours:\n  - id: dup\n    name: One\n  - id: dup\n    name: Two\n",
            encoding="utf-8",
        )
        store = BehaviourStore(path)
        with pytest.raises(ValueError, match="duplicate behaviour id"):
            store.load()

    def test_yaml_is_human_editable(self, tmp_path: Path) -> None:
        store = BehaviourStore(tmp_path / "behaviours.yaml")
        store.save([end_of_work_day()])
        text = (tmp_path / "behaviours.yaml").read_text()
        assert "End of work day" in text
        assert "binary_sensor.office_presence" in text

    def test_malformed_time_field_still_loads_via_store(self, tmp_path: Path) -> None:
        """F3 regression: a stray bad time bound is a recoverable field — it is
        coerced to None and the store loads (setup not delayed). A structurally
        meaningless row is a separate, deliberately-loud case (below)."""
        path = tmp_path / "behaviours.yaml"
        path.write_text(
            "version: 1\nbehaviours:\n"
            "  - id: odd\n    name: Odd window\n    steps: []\n    time_start: nonsense\n",
            encoding="utf-8",
        )
        loaded = BehaviourStore(path).load()
        assert [b.id for b in loaded] == ["odd"]
        assert loaded[0].time_start is None

    def test_row_missing_id_raises(self, tmp_path: Path) -> None:
        """The deliberate loud failure: a meaningless row (no id) must raise, so
        setup retries rather than booting empty and clobbering the file on the
        next save (save() persists exactly the in-memory rows)."""
        path = tmp_path / "behaviours.yaml"
        path.write_text("version: 1\nbehaviours:\n  - name: no id\n", encoding="utf-8")
        with pytest.raises(KeyError):
            BehaviourStore(path).load()


def test_parse_weekdays_one_rule_for_every_source() -> None:
    """Review #5 F9: four near-duplicate weekday coercions (two store loads,
    two LLM-reply parses) became one — ints and numeric strings in, bools,
    floats and out-of-range ids out, never a raise."""
    from custom_components.phil9000.models import parse_weekdays

    assert parse_weekdays([1, "5", 9, True, None, "x"]) == {1, 5}
    assert parse_weekdays([8, 0, -1]) == set()  # dropped, never clamped
    assert parse_weekdays(None) == set()
    assert parse_weekdays("3") == set()  # a bare string is not a list
    assert parse_weekdays([3.5]) == set()  # floats are not weekday ids


class TestHandEditedRoots:
    """Review #5 F5: the lenient stores promised "a damaged file is an empty
    store, never a setup failure", but only YAML syntax errors were caught:
    a hand-edited non-mapping root (a bare list of rows is the classic) made
    raw.get raise AttributeError, and a value-less "events:"/"runs:" key made
    the row filter raise TypeError — both escaped and sank setup."""

    def test_list_root_reads_as_empty_not_a_crash(self, tmp_path: Path) -> None:
        from custom_components.phil9000.recording import RecordingSession

        path = tmp_path / "rows.yaml"
        path.write_text("- at: x\n  entity_id: light.y\n", encoding="utf-8")
        assert EventRingStore(path).load() == []
        assert AnalysisLogStore(path).load() == []
        assert RecordingStore(path).load() == RecordingSession()

    def test_binary_file_reads_as_empty_not_a_crash(self, tmp_path: Path) -> None:
        # Review #6: a file saved as binary raises UnicodeDecodeError (a
        # ValueError) while reading — the old (OSError, YAMLError) catch
        # let it escape and sink setup.
        for store_cls, name in (
            (EventRingStore, "events_ring.yaml"),
            (AnalysisLogStore, "analysis_log.yaml"),
            (RecordingStore, "recording.yaml"),
        ):
            path = tmp_path / name
            path.write_bytes(b"\xff\xfe\x00not utf-8 at all")
            store_cls(path).load()  # must not raise
        events = tmp_path / "events.yaml"
        events.write_text("version: 1\nevents:\n", encoding="utf-8")  # null, not []
        assert EventRingStore(events).load() == []
        runs = tmp_path / "analysis_log.yaml"
        runs.write_text("runs:\n", encoding="utf-8")
        assert AnalysisLogStore(runs).load() == []

    def test_strict_stores_report_root_damage_loudly(self, tmp_path: Path) -> None:
        # Behaviours and the native registry never start "empty" over damage
        # (the next save would eat the file) — but they must SAY so: a
        # ValueError about the root, not a raw AttributeError from raw.get.
        path = tmp_path / "behaviours.yaml"
        path.write_text("- id: x\n", encoding="utf-8")
        with pytest.raises(ValueError, match="root must be a mapping"):
            BehaviourStore(path).load()
        native = tmp_path / "native.yaml"
        native.write_text("- id: x\n", encoding="utf-8")
        with pytest.raises(ValueError, match="root must be a mapping"):
            NativeAutomationStore(native).load()


class TestAnalysisLogStore:
    def test_missing_file_starts_empty(self, tmp_path: Path) -> None:
        assert AnalysisLogStore(tmp_path / "analysis_log.yaml").load() == []

    def test_round_trip_preserves_order(self, tmp_path: Path) -> None:
        store = AnalysisLogStore(tmp_path / "analysis_log.yaml")
        entries = [
            {"at": "2026-11-22T03:30:00+00:00", "level": "info", "message": "Run started"},
            {"at": "2026-11-22T03:30:12+00:00", "level": "error", "message": "Run failed"},
        ]
        store.save(entries)
        assert store.load() == entries

    def test_damaged_file_is_tolerated(self, tmp_path: Path) -> None:
        path = tmp_path / "analysis_log.yaml"
        path.write_text("{{{not yaml", encoding="utf-8")
        assert AnalysisLogStore(path).load() == []

    def test_junk_entries_are_dropped(self, tmp_path: Path) -> None:
        store = AnalysisLogStore(tmp_path / "analysis_log.yaml")
        store.save([{"at": "x", "level": "info", "message": "ok"}])  # type: ignore[list-item]
        path = tmp_path / "analysis_log.yaml"
        path.write_text(
            "runs:\n- at: 2026-11-22T03:30:00+00:00\n  level: info\n  message: ok\n- junk\n",
            encoding="utf-8",
        )
        loaded = store.load()
        assert len(loaded) == 1
        assert loaded[0]["message"] == "ok"
