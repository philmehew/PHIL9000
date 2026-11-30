"""Analysis failures shared by every layer split out of analysis.py (refactor 2.1).

Pure Python — no Home Assistant imports (guarded by tests/test_purity.py).
"""

from __future__ import annotations


class AnalysisUnavailableError(Exception):
    """Raised when a run cannot proceed (no recorder, no history, agent error)."""


class AuthoringError(ValueError):
    """A proposal's automation could not be authored.

    Distinct from :class:`AnalysisUnavailableError` (the agent is down) and
    from ``learned.LearnedCreateError`` (the pattern cannot compile): this is
    the authoring seam's own, user-presentable failure, raised when even the
    deterministic build has nothing valid to produce.
    """
