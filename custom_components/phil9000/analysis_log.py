"""The analysis log subsystem (split from analysis.py, refactor 2.1).

``log_run`` appends the in-memory ring the panel shows and schedules the
persisted copy under the runtime's log lock; ``llm_pass`` is the one-pass
lifecycle (in-flight guard, start/finish/error entries, notify-on-result).
Both ``__init__`` and ``websocket_api`` touch this through the ``analysis``
re-exports.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .const import (
    ANALYSIS_LOG_LIMIT,
)
from .errors import AnalysisUnavailableError

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import Phil9000Runtime

_LOGGER = logging.getLogger(__name__)


def log_run(runtime: Phil9000Runtime, level: str, message: str) -> None:
    """Record one analysis-log line: system log, panel ring buffer, live push.

    Entries newest-last, capped at ANALYSIS_LOG_LIMIT. The file write happens
    once per run (see async_run_analysis) — a run is rare and short, and a
    single awaited save avoids racing executor writes over the file.

    Each entry carries ``running`` — whether a run is still in flight after
    this event — so the panel can show/hide its "Analysis running…" status
    from the live pushes alone.
    """
    line = "PHIL9000 analysis: %s"
    (_LOGGER.error if level == "error" else _LOGGER.info)(line, message)
    entry = {
        "at": datetime.now(UTC).isoformat(),
        "level": level,
        "message": message,
        "running": runtime.analysis_running,
    }
    runtime.analysis_log.append(entry)
    del runtime.analysis_log[:-ANALYSIS_LOG_LIMIT]
    for subscriber in list(runtime.analysis_log_subscribers):
        # Review #4 (hm): a dead websocket connection must not kill the run
        # halfway through (the activity/recording pushes guard the same way).
        try:
            subscriber(dict(entry))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("PHIL9000 analysis-log subscriber failed", exc_info=True)


class _LlmPass:
    """Handle yielded by :func:`llm_pass`; its ``finish`` emits the terminal line."""

    def __init__(self, runtime: Phil9000Runtime, error_prefix: str, started_at: float) -> None:
        self._runtime = runtime
        self.error_prefix = error_prefix
        self.started_at = started_at
        self.finished = False

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    def finish(self, message: str, *, level: str = "info") -> None:
        # Clear the in-flight flag BEFORE the terminal log, so the last
        # live-pushed entry carries running:False — otherwise the panel's
        # "running…" banner sticks forever (finding 4).
        self._runtime.analysis_running = False
        self.finished = True
        log_run(self._runtime, level, message)


@asynccontextmanager
async def llm_pass(
    hass: HomeAssistant,
    runtime: Phil9000Runtime,
    *,
    error_prefix: str,
    started: str,
) -> AsyncIterator[_LlmPass]:
    """One LLM pass's shared lifecycle, so finding 4's invariant holds by
    construction.

    Refuses re-entry, sets the running flag, logs ``started``, and — whatever
    the body does — guarantees exactly ONE terminal log line with the flag
    already cleared, then persists the analysis log. Recording mutations
    persist INSIDE the staging block (under runtime.recording_command()),
    never from here: review #5 F2 — persisting after the command lock is
    released lets a panel command mutate the session while this executor
    write serialises it, a torn snapshot landing on disk. The body runs
    with a :class:`_LlmPass` handle and calls
    ``run.finish(message)`` for its own success line (an unremarkable pass that
    forgets gets a default "Finished in Ns"). No error path can log while the
    flag is still set: that ordering used to live in every pass's ``except`` and
    broke in exactly one of them.
    """
    if runtime.analysis_running:
        raise AnalysisUnavailableError("a PHIL9000 LLM run is already in progress")
    runtime.analysis_running = True
    run = _LlmPass(runtime, error_prefix, time.monotonic())
    log_run(runtime, "info", started)
    try:
        yield run
    except AnalysisUnavailableError as err:
        if not run.finished:
            run.finish(f"{error_prefix}: {err}", level="error")
        raise
    except Exception as err:  # noqa: BLE001 — log, then let the caller surface it
        run.finish(f"{error_prefix}: {type(err).__name__}: {err}", level="error")
        raise
    else:
        if not run.finished:
            run.finish(f"Finished in {run.elapsed:.0f}s")
    finally:
        runtime.analysis_running = False
        await runtime.async_persist_analysis_log(hass)
