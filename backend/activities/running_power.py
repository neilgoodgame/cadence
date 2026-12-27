"""Match Java's RunningPowerSanitizer for new uploads and historical records."""

from collections.abc import Iterable


def sanitize_sample[T: float](power: T | None, ceiling: int) -> T | None:
    """Treat a footpod spike as a missing sample, preserving its place in the stream."""
    return None if power is not None and power > ceiling else power


def sanitize_power[T: float](values: Iterable[T | None], sport: str, ceiling: int) -> list[T | None]:
    if sport != "run":
        return list(values)
    return [sanitize_sample(value, ceiling) for value in values]
