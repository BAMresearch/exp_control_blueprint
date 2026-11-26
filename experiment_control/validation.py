"""Validation shared by hardware commands, drivers, and recipe timing."""
import math


def finite_number(value, *, label="Value", error_type=ValueError):
    """Return a finite float or raise error_type with the offending field name.

    Reject nonnumeric inputs, NaN, and either infinity before device execution.
    Range and integer requirements remain the responsibility of the caller.
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise error_type(f"{label} must be a finite number; got {value!r}") from exc
    if not math.isfinite(number):
        raise error_type(f"{label} must be finite (not NaN or infinity); got {value!r}")
    return number
