"""Tiny demo: replay a synthetic week and show the support audit's verdict.

PHIL9000 no longer detects in a runtime loop — Home Assistant runs its
automations. What the deterministic core still does is *audit*: replay a
discovered pattern against history and decide whether it is real or a phantom.
This shows that, end to end, with no Home Assistant involved.
"""

from datetime import datetime

from custom_components.phil9000.seed import end_of_work_day
from custom_components.phil9000.support import replay

OFFICE = "binary_sensor.office_presence"
KITCHEN = "binary_sensor.kitchen_presence"


def main() -> None:
    behaviour = end_of_work_day()
    # A weekday late-afternoon handoff, three days running.
    history = {
        OFFICE: [
            (datetime(2026, 11, 23, 17, 30), "off"),
            (datetime(2026, 11, 24, 17, 28), "off"),
            (datetime(2026, 11, 25, 17, 31), "off"),
        ],
        KITCHEN: [
            (datetime(2026, 11, 23, 17, 32), "on"),
            (datetime(2026, 11, 24, 17, 30), "on"),
            (datetime(2026, 11, 25, 17, 33), "on"),
        ],
    }
    support = replay(
        behaviour.steps, behaviour.weekdays, behaviour.time_start, behaviour.time_end, history
    )
    print(f"Pattern: {behaviour.name}")
    print(f"  audited support: seen {support.occurrences}× over {len(history[OFFICE])} days")
    if support.median_gap_seconds is not None:
        print(f"  median first→last gap: {support.median_gap_seconds:.0f}s")
    if support.occurrences == 0:
        print("  verdict: phantom — not in the recorded history, drop it")
    elif (
        behaviour.time_start
        and behaviour.time_end
        and support.covers(behaviour.time_start, behaviour.time_end)
    ):
        print(
            f"  verdict: real routine — keep (window {behaviour.time_start}–{behaviour.time_end})"
        )
    else:  # pragma: no cover - the seeded demo always covers its window
        print(
            "  verdict: real but the declared window misses most matches — rewrite to the cluster"
        )


if __name__ == "__main__":
    main()
