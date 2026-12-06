"""Issue #636 (part 1): turns a set of flagged seconds into [start_t, end_t] inclusive runs - the
one bit of run bookkeeping cadence_lock_detection, hr_model_detection and spike_detection all
share. Mirrors backend_java's activities/calc/FlagRuns - keep the two in sync."""


def runs_from_seconds(seconds, max_gap_s: int = 1) -> list[tuple[int, int]]:
    """Groups sorted seconds into runs, starting a new run whenever the next second is more than
    max_gap_s after the previous one (max_gap_s=1 means strictly consecutive)."""
    ordered = sorted(seconds)
    if not ordered:
        return []
    runs: list[tuple[int, int]] = []
    start = prev = ordered[0]
    for t in ordered[1:]:
        if t - prev > max_gap_s:
            runs.append((start, prev))
            start = t
        prev = t
    runs.append((start, prev))
    return runs


def merge_close_runs(runs: list[tuple[int, int]], max_gap_s: int) -> list[tuple[int, int]]:
    """Merges runs separated by at most max_gap_s seconds of unflagged data."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(runs):
        if merged and start - merged[-1][1] - 1 <= max_gap_s:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
