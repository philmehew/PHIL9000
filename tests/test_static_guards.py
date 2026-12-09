"""Static guards: source-level rules that keep known failure classes out.

Like test_purity.py these inspect source text rather than behaviour, so they
fail fast and explain themselves. This one retires the wall-clock time-bomb
class: a test fixed RED twice (the press-digest tests, and an earlier feed
test) because an event-ring row carried a hard-coded timestamp that silently
aged out of a ``now``-relative lookback window days after the test was
written — a failure no commit caused and no code review catches.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# Any fixed calendar date in a ring row is the bomb: the ring is read with
# ``since = now - window`` (passes.ring_history, history's 168h feed), so a
# literal that must sit INSIDE that window goes red within window-days of
# being written. Build ring timestamps relative to now instead — see
# ``_recent_press_at()`` in tests/test_analysis.py.
FIXED_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

# A seed site that genuinely needs a fixed timestamp (a row only checked
# for verbatim persistence, never fed to a now-window) may opt out by
# putting this marker on any line of the seeding statement, with a reason.
LITERAL_OK = "static-guard: literal-ok"


def _ring_seed_sites(tree: ast.Module):
    """Yield (node, arg_nodes) for every write into the event ring.

    Covers ``runtime.event_rows.append(...)``, ``.extend(...)``, and
    assignments to ``event_rows`` (``.clear()`` carries no rows, so it is
    not a seed site).
    """
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"append", "extend"}
            and "event_rows" in ast.unparse(node.func.value)
        ):
            yield node, node.args
        elif isinstance(node, ast.Assign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any("event_rows" in ast.unparse(t) for t in targets):
                yield node, [node.value]


def _offences(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    source_lines = text.splitlines()
    try:
        tree = ast.parse(text)
    except SyntaxError:  # pragma: no cover - a broken test file fails collection first
        return []
    found = []
    for node, args in _ring_seed_sites(tree):
        span = "\n".join(source_lines[node.lineno - 1 : node.end_lineno or node.lineno])
        if LITERAL_OK in span:
            continue
        for arg in args:
            for sub in ast.walk(arg):
                if (
                    isinstance(sub, ast.Constant)
                    and isinstance(sub.value, str)
                    and FIXED_DATE.search(sub.value)
                ):
                    found.append(f"{path.name}:{sub.lineno}: {sub.value!r}")
    return found


def test_guard_flags_literals_honours_markers(tmp_path: Path) -> None:
    """The guard itself: a literal trips it, a relative time passes, and
    the documented marker exempts with the statement untouched."""
    bad = tmp_path / "t_bad.py"
    bad.write_text('runtime.event_rows.append({"at": "2026-01-02T03:04:00+00:00"})\n')
    assert _offences(bad)

    good = tmp_path / "t_good.py"
    good.write_text("runtime.event_rows.extend([{'at': (now - timedelta(days=1)).isoformat()}])\n")
    assert not _offences(good)

    marked = tmp_path / "t_marked.py"
    marked.write_text(
        f"runtime.event_rows.append(  # {LITERAL_OK} persistence-only row\n"
        '    {"at": "2026-01-02T03:04:00+00:00"})\n'
    )
    assert _offences(marked) == []

    # .clear() carries no rows — not a seed site even in file with one.
    cleared = tmp_path / "t_clear.py"
    cleared.write_text("runtime.event_rows.clear()\n")
    assert not _offences(cleared)


def test_event_ring_fixtures_never_hard_code_a_date() -> None:
    """Ring rows must carry timestamps relative to now, never literals.

    Known limitation: a date parked in a variable (``rows = [...];
    event_rows.extend(rows)``) is invisible to a seed-site scan. Keep ring
    fixtures inline at the append/extend, or derive them with
    ``_recent_press_at()``-style helpers, and the guard sees them.
    """
    offences: list[str] = []
    for path in sorted(TESTS.glob("*.py")):
        offences.extend(_offences(path))
    assert not offences, (
        "Event-ring fixtures must not hard-code calendar dates — they age "
        "out of the now-relative lookback window and the test springs red "
        "on a future morning with no culprit commit. Offenders:\n  "
        + "\n  ".join(offences)
        + "\nFix: derive the timestamp from datetime.now(UTC) (see "
        "_recent_press_at() in test_analysis.py). If the row is genuinely "
        "never read through a now-window (pure persistence check), mark "
        f"the seeding statement with a '{LITERAL_OK}' comment and a reason."
    )


# -- the panel's error banner --------------------------------------------------

PANEL_JS = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "phil9000"
    / "frontend"
    / "panel.js"
)


def _js_method_body(source: str, declaration: str) -> str:
    """A JS method's braces-matched body; ``declaration`` must be unique."""
    start = source.index(declaration)
    open_brace = source.index("{", start)
    depth = 0
    for index in range(open_brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace : index + 1]
    raise AssertionError(f"unbalanced braces after {declaration!r}")


def test_panel_error_banner_ownership() -> None:
    """Only an operation clears the panel's error banner, never a refresh.

    Two halves of one rule. (a) ``_refresh()`` must not CLEAR
    ``this._error``: it is awaited AFTER a failed command's catch
    (``_recordPropose``, ``_authorLearned``, ``_send``), so a clear there
    wiped the refusal before it rendered — the panel flashed its
    "can take a minute" spinner and then showed nothing, with no error and
    no log. (b) Each operation that fires such a command must clear the
    banner when it starts, or a refusal from a previous attempt would linger
    over a success.
    """
    source = PANEL_JS.read_text(encoding="utf-8")
    refresh = _js_method_body(source, "async _refresh(")
    assert "this._error = null" not in refresh, (
        "panel.js _refresh() must not CLEAR this._error — it runs after a "
        "failed command's catch, so clearing there wipes the refusal before "
        "it renders. Operations clear their own error at their start instead. "
        "(_refresh may still SET the error when its own fetch fails.)"
    )
    for declaration in ("_send(payload)", "async _recordPropose(", "async _authorLearned("):
        assert "this._error = null" in _js_method_body(source, declaration), (
            f"panel.js {declaration} must clear this._error when it starts — "
            "the operation owns the banner; _refresh() must not clear it."
        )
