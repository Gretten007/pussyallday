"""Manual verification script for Step 0 R-multiple logic.

Covers 4 required cases:
1) Buy win
2) Buy loss
3) Sell win
4) Sell loss
Plus a guard case for zero risk distance.
"""

from __future__ import annotations

from supervisor import _compute_r_multiple


def _assert_close(actual: float | None, expected: float | None, label: str) -> None:
    if actual is None and expected is None:
        print(f"OK: {label} -> None")
        return
    if actual is None or expected is None:
        raise AssertionError(f"{label}: expected {expected}, got {actual}")
    if abs(actual - expected) > 1e-9:
        raise AssertionError(f"{label}: expected {expected}, got {actual}")
    print(f"OK: {label} -> {actual:.3f}")


def run() -> None:
    # Buy win: entry 100, exit 110, initial SL 95 => risk=5 => +2R
    _assert_close(_compute_r_multiple("LONG", 100.0, 110.0, 95.0), 2.0, "Buy win")

    # Buy loss: entry 100, exit 97.5, initial SL 95 => risk=5 => -0.5R
    _assert_close(_compute_r_multiple("BUY", 100.0, 97.5, 95.0), -0.5, "Buy loss")

    # Sell win: entry 100, exit 90, initial SL 105 => risk=5 => +2R
    _assert_close(_compute_r_multiple("SHORT", 100.0, 90.0, 105.0), 2.0, "Sell win")

    # Sell loss: entry 100, exit 102.5, initial SL 105 => risk=5 => -0.5R
    _assert_close(_compute_r_multiple("SELL", 100.0, 102.5, 105.0), -0.5, "Sell loss")

    # Guard case: invalid/zero risk distance should return None.
    _assert_close(_compute_r_multiple("LONG", 100.0, 110.0, 100.0), None, "Zero risk distance")

    print("\nAll R-multiple checks passed.")


if __name__ == "__main__":
    run()
