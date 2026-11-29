"""Phase 4: hand surviving engine-run behaviours over to Home Assistant.

The detection engine retired in this release: live events feed no
behaviours, and what used to run — rows confirmed before the native
migration — must become real automations or they silently stop working.
``async_run_conversion`` is that one-time pass, scheduled by setup once
Home Assistant is up (the create gate's whitelist expands against the live
state machine, which is still empty mid-startup).

The rules are conservative — a conversion must never lose a working
behaviour or sink setup:

* **CONFIRMED rows (both ``rec-`` and ``llm-``)** go through the exact
  Phase 3 create gate (compile → whitelist → HA validator → writer) with
  ``source="converted"`` and the row's own ``created_at`` carried over.
* **Candidates and dismissed rows stay put** — they never ran, and the
  nightly owns them.
* **A row that fails** (entity gone, service gone, uncompilable shape)
  stays as it is, with the reason in the analysis log. The engine no
  longer runs leftovers either, so their cards say so; fixing the row and
  restarting retries it, and confirming it re-runs the gate immediately.

There is deliberately no "conversion done" marker: converted rows are
removed from the engine, so an empty scan is the whole idempotency guard —
and warnings repeat while leftovers exist, which beats a one-shot marker
that would hide a row nobody is running. Before the first write the store
is copied once to ``behaviours.yaml.pre-conversion.bak``.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import analysis
from .learned import async_create_from_behaviour
from .models import BehaviourStatus

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime
    from .models import Behaviour, NativeAutomationRecord

_LOGGER = logging.getLogger(__name__)

BACKUP_SUFFIX = ".pre-conversion.bak"


@dataclass(slots=True)
class ConversionReport:
    """Outcome of one pass: what became automations and what could not."""

    converted: list[NativeAutomationRecord] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (name, reason)

    @property
    def attempted(self) -> bool:
        return bool(self.converted or self.failed)


def confirmed_rows(runtime: Phil9000Runtime) -> list[Behaviour]:
    """Engine rows the retired engine used to run — the conversion targets."""
    return [
        behaviour
        for behaviour in runtime.engine.behaviours.values()
        if behaviour.status is BehaviourStatus.CONFIRMED
    ]


def _backup(store_path: Path) -> None:
    """Copy behaviours.yaml aside once — the pre-conversion state is precious."""
    backup = store_path.with_name(store_path.name + BACKUP_SUFFIX)
    if backup.exists() or not store_path.exists():
        return
    shutil.copy2(store_path, backup)


async def async_run_conversion(hass: HomeAssistant, runtime: Phil9000Runtime) -> ConversionReport:
    """Convert every CONFIRMED engine row to a native automation; never raises.

    Each row is isolated: one broken row only reports itself. The analysis
    log records the pass and every failure so the panel shows what happened
    without digging through the HA log.
    """
    report = ConversionReport()
    rows = confirmed_rows(runtime)
    if not rows:
        return report
    if not hass.services.has_service("automation", "reload"):
        # No automation engine (stripped install): leftovers cannot become
        # anything yet — say so loudly instead of failing each row cryptically.
        analysis.log_run(
            runtime,
            "error",
            f"{len(rows)} legacy behaviour(s) await conversion, but Home Assistant's "
            "automation engine is unavailable — nothing runs them until it loads",
        )
        await analysis.async_persist_log(hass, runtime)
        return report
    analysis.log_run(
        runtime,
        "info",
        f"Converting {len(rows)} engine behaviour(s) to Home Assistant automations",
    )
    await hass.async_add_executor_job(_backup, Path(runtime.store.path))
    for behaviour in sorted(rows, key=lambda b: (b.created_at or "", b.id)):
        try:
            record = await async_create_from_behaviour(
                hass,
                runtime,
                behaviour,
                source="converted",
                created_at=behaviour.created_at,
            )
        except Exception as err:  # noqa: BLE001 — one broken row must not sink the rest
            report.failed.append((behaviour.name, str(err)))
            analysis.log_run(
                runtime,
                "error",
                f"Could not convert “{behaviour.name}”: {err} — the row stays in "
                "behaviours.yaml and nothing runs it",
            )
            continue
        report.converted.append(record)
        analysis.log_run(
            runtime,
            "info",
            f"Converted “{behaviour.name}” to a Home Assistant automation ({behaviour.id})",
        )
    await analysis.async_persist_log(hass, runtime)
    return report
