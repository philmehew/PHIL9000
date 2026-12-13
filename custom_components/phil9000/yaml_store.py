"""YAML persistence for behaviours and the analysis run log.

Per the MVP plan, PHIL9000's own storage is limited to behaviours (the
observation data lives in HA's recorder). YAML in the config directory is
user-editable and versionable; writes are atomic.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

import yaml

from .models import Behaviour, NativeAutomationRecord
from .recording import RecordingSession

_LOGGER = logging.getLogger(__name__)

_SCHEMA_VERSION = 1


# The one YAML shape for this integration's own dumps:
# key order preserved, unicode literal. Both the string form (prompts and
# panel previews) and the file form (every store) share it, so the two can
# never disagree about what our YAML looks like.
DUMP_OPTIONS: dict[str, Any] = {"sort_keys": False, "allow_unicode": True}


def dump_yaml_string(obj: Any) -> str:
    """Serialize to YAML text in the integration's shape (prompts, preview
    cards) — the string sibling of :func:`atomic_yaml_dump` (3.5)."""
    return yaml.safe_dump(obj, **DUMP_OPTIONS)


def atomic_yaml_dump(path: Path, payload: Any) -> None:
    """Write ``payload`` as YAML without ever leaving a half-written file.

    Dump to a temp file in the destination directory, then ``os.replace`` it
    over the target — an atomic rename within one filesystem. A crash
    mid-write leaves the previous file intact, and the temp file is removed
    on any failure so nothing litters the config dir. THE atomic-YAML
    primitive for the whole integration: every store here and the native
    automation writer (automation_writer.py) share it, so the durability
    guarantee cannot drift between them. The dumps all use the same options
    (key order preserved, unicode literal).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(payload, fh, **DUMP_OPTIONS)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# Keys already warned by log_once (see below). Module-level: the file state
# it describes outlives any one config entry's lifetime.
_logged_once: set[str] = set()
_LOG_ONCE_LIMIT = 64


def log_once(key: str, msg: str, *args: Any) -> None:
    """Warn about a persistent file-state problem exactly once per state.

    The rule the 2026-12-13 spam incident taught: a warning that repeats on
    every read/rescan of an unchanged damaged file is noise, not signal. The
    caller's key must identify the damage (kind + its identity), so genuinely
    new damage still logs. Bounded so a long-lived process cannot grow it.
    """
    if key in _logged_once:
        return
    if len(_logged_once) >= _LOG_ONCE_LIMIT:
        _logged_once.clear()
    _logged_once.add(key)
    _LOGGER.warning(msg, *args)


def raw_stat_key(path: Path) -> tuple[float, int]:
    """(mtime, size) identifying one on-disk file state; (0.0, 0) if unreadable."""
    try:
        stat = path.stat()
    except OSError:
        return (0.0, 0)
    return (stat.st_mtime, stat.st_size)


def _lenient_yaml_mapping(path: Path, label: str) -> dict[str, Any] | None:
    """Parse a lenient store file: any damage reads as None, never a raise.

    "Damage" is unreadable, unparseable, AND a hand-edited non-mapping root
    — a bare list of rows is the classic hand edit. The lenient catch is
    deliberately broad: ``raw.get`` raises AttributeError on a list root and
    a value-less ``events:`` key raises TypeError in the row filter. The
    promise these stores make: a damaged file is an empty store, never a
    setup failure.
    """
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw: Any = yaml.safe_load(fh) or {}
    except (OSError, ValueError, yaml.YAMLError):
        # ValueError covers UnicodeDecodeError: a hand-saved binary file is
        # damage like any other, not a setup crash. Keyed by the file state
        # (HA's reload-retry loop re-reads an unchanged damaged file; one
        # warning per state — see log_once above).
        log_once(
            f"unreadable:{label}:{raw_stat_key(path)}",
            "PHIL9000 ignoring unreadable %s %s",
            label,
            path,
        )
        return None
    if not isinstance(raw, dict):
        log_once(
            f"damaged-root:{label}:{type(raw).__name__}:{raw_stat_key(path)}",
            "PHIL9000 ignoring damaged %s %s: root is a %s, not a mapping",
            label,
            path,
            type(raw).__name__,
        )
        return None
    return raw


class BehaviourStore:
    """Loads and saves a list of Behaviours from a single YAML file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    # -- reading -------------------------------------------------------

    def load(self) -> list[Behaviour]:
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8") as fh:
            raw: Any = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"root must be a mapping, got {type(raw).__name__}")
        entries = raw.get("behaviours", [])
        behaviours: list[Behaviour] = []
        seen_ids: set[str] = set()
        for entry in entries:
            # No per-row skip here on purpose: save() persists exactly the
            # in-memory rows, so silently dropping a row on load would delete it
            # from disk on the next save. A structurally meaningless row (no id/
            # name) therefore raises → setup retries and the file is preserved.
            # Recoverable field problems (a bad time/weekday) are tolerated in
            # Behaviour.from_dict, so they never reach here as an error.
            behaviour = Behaviour.from_dict(entry)
            if behaviour.id in seen_ids:
                raise ValueError(f"duplicate behaviour id: {behaviour.id}")
            seen_ids.add(behaviour.id)
            behaviours.append(behaviour)
        return behaviours

    # -- writing -------------------------------------------------------

    def save(self, behaviours: list[Behaviour]) -> None:
        payload = {
            "version": _SCHEMA_VERSION,
            "behaviours": [b.to_dict() for b in behaviours],
        }
        atomic_yaml_dump(self.path, payload)


class RecordingStore:
    """Loads and saves the recording session (atomic write, lenient load).

    A recording in progress is user effort, so the write happens on every
    mutation; but a damaged file is an empty session, never a setup failure —
    the patterns that matter live in behaviours.yaml.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> RecordingSession:
        raw = _lenient_yaml_mapping(self.path, "recording file")
        if raw is None:
            return RecordingSession()
        recording = raw.get("recording")
        return RecordingSession.from_dict(recording if isinstance(recording, dict) else {})

    def save(self, session: RecordingSession) -> None:
        payload = {"version": _SCHEMA_VERSION, "recording": session.to_dict()}
        atomic_yaml_dump(self.path, payload)


class EventRingStore:
    """Loads and saves the rolling buffer of event-entity firings (plain rows).

    Lenient like the analysis log: this is history for the feed and the LLM
    digest, not user data — a damaged file starts the ring empty.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[dict[str, Any]]:
        raw = _lenient_yaml_mapping(self.path, "events ring")
        if raw is None:
            return []
        events = raw.get("events")
        if not isinstance(events, list):  # missing, or a value-less "events:"
            return []
        return [e for e in events if isinstance(e, dict) and e.get("at") and e.get("entity_id")]

    def save(self, rows: list[dict[str, Any]]) -> None:
        payload = {"version": _SCHEMA_VERSION, "events": rows}
        atomic_yaml_dump(self.path, payload)


class AnalysisLogStore:
    """Loads and saves the recent analysis runs (plain dicts).

    More forgiving than the behaviour store: the log is decoration, not
    data — a missing or damaged file simply starts the buffer empty.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[dict[str, Any]]:
        raw = _lenient_yaml_mapping(self.path, "analysis log")
        if raw is None:
            return []
        entries = raw.get("runs")
        if not isinstance(entries, list):  # missing, or a value-less "runs:"
            return []
        return [e for e in entries if isinstance(e, dict) and e.get("at")]

    def save(self, entries: list[dict[str, Any]]) -> None:
        atomic_yaml_dump(self.path, {"runs": entries})


class NativeAutomationStore:
    """Persists the registry of automations PHIL9000 created natively in HA.

    Same style as BehaviourStore: user-editable YAML, atomic writes. HA owns
    the runtime (automations.yaml); this file is PHIL9000's record — the
    demo evidence, the description, the HA automation id.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[NativeAutomationRecord]:
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8") as fh:
            raw: Any = yaml.safe_load(fh) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"root must be a mapping, got {type(raw).__name__}")
        entries = raw.get("automations", [])
        records: list[NativeAutomationRecord] = []
        seen_ids: set[str] = set()
        for entry in entries:
            record = NativeAutomationRecord.from_dict(entry)
            if record.id in seen_ids:
                raise ValueError(f"duplicate native automation id: {record.id}")
            seen_ids.add(record.id)
            records.append(record)
        return records

    def save(self, records: list[NativeAutomationRecord]) -> None:
        payload = {
            "version": _SCHEMA_VERSION,
            "automations": [r.to_dict() for r in records],
        }
        atomic_yaml_dump(self.path, payload)
