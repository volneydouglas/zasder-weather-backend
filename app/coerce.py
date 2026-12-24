"""One rule for "is this a number, and which" (2.9).

A reading reaches the code as whatever its source sent: a float, an int,
a numeric string (SQLite keeps text in a REAL column; a hub posts form
fields), a bool that a JSON decoder or a careless `or 0` produced, None,
NaN or infinity from a decoder that accepted them. Until 2.9 thirty-one
private helpers (`_f`, `_num`, `_finite`, `to_float`, `num`) answered the
question in thirty-one modules and did not agree: climate's and
derived's accepted a bool (`float(True) == 1.0`), stories' and reports'
refused it, forecast_hourly's refused a numeric string that `float()`
parses (2.9 architecture review, backend A6). "Absent is not zero" is the
repository's recurring bug family, and thirty-one definitions of the
boundary is how it keeps reproducing.

The rule, pinned in tests/test_pure.py:

  * None and a bool are None. A bool is never a measurement; one reached
    SQLite as 1.0 once already (archive_import).
  * a numeric string is its number, surrounding whitespace ignored; an
    empty or non-numeric string is None.
  * NaN and the infinities are None, whatever type carried them: a
    non-finite float crashes JSONResponse on the read path and poisons
    every comparison.
  * anything else that `float()` cannot take is None.

A leaf: imports nothing from the package.
"""
from __future__ import annotations

import math


def finite(v: object) -> float | None:
    """The finite float `v` denotes, or None (see the module docstring)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return None
    try:
        f = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def finite_number(v: object) -> float | None:
    """`finite` for a source that speaks typed JSON (Open-Meteo, The Weather
    Company, WeatherFlow): there a string in a numeric field is a corrupted
    field, not a number stored as text, so it is None. Everything else is
    the same rule."""
    return None if isinstance(v, str) else finite(v)
