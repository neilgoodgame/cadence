"""Issue #636 (part 1): power-to-HR model residual check - the general HR plausibility test. HR is
modelled as a lagged linear response to power:

    HR(t) = a + b * P~(t) + c * t_minutes

where P~ is power exponentially smoothed with time constant tau_s (HR kinetics), and c is a small
cardiac-drift term. The model is fitted on trusted seconds, and any stretch where measured HR stays
more than residual_bpm from the prediction for min_duration_s or longer is flagged. One check
catches locks, dropouts and stuck values without a special rule for each.

Pure computation: fitting and detection take plain {t: value} series. Choosing which activities to
fit on (this one, or the athlete's recent ones) is stream_flag_service's job. Mirrors
backend_java's activities/calc/HrPowerModel - keep the two in sync."""

import math
from dataclasses import dataclass
from statistics import median

from .flag_runs import merge_close_runs, runs_from_seconds

DEFAULT_TAU_S = 45
DEFAULT_RESIDUAL_BPM = 15.0
DEFAULT_MIN_DURATION_S = 30
# HR lags power at the start of an activity by more than P~ alone models, so the opening seconds
# are left out of both the fit and detection.
ONSET_EXCLUDE_S = 120
# A fit is trusted for detection when it has this many trusted seconds and predicts them to within
# MAX_RMSE_FRACTION x residual_bpm. RMSE, not R2: a steady run has little HR variance to explain,
# so its R2 is low even when the model predicts every second within a few bpm - exactly the case
# a lock hides in. Otherwise the caller falls back to a pooled fit on recent activities.
MIN_TRUSTED_SAMPLES = 600
MAX_RMSE_FRACTION = 0.5
# After a first fit, seconds with |residual| > this x residual_bpm are dropped and the model
# refitted once, so artefacts the other detectors missed don't drag the fit toward themselves.
_OUTLIER_FACTOR = 2.0
# Flagged stretches separated by at most this many seconds (unflagged, or missing HR) are bridged
# *before* the min_duration_s test, so a short tail after an HR dropout still extends the run to
# the end of the artefact instead of being dropped as too short on its own.
DEFAULT_MAX_GAP_S = 10
# A pooled fit only borrows the target activity's own intercept when it has this many trusted
# seconds; otherwise it uses the mean intercept across the recent activities.
_MIN_TARGET_INTERCEPT_SAMPLES = 30


@dataclass(frozen=True)
class HrModel:
    a: float
    b: float
    c: float
    tau_s: int
    r2: float
    rmse_bpm: float
    n_samples: int
    fit_source: str  # "activity" or "recent"

    def predict(self, smoothed_power: float, t: int) -> float:
        return self.a + self.b * smoothed_power + self.c * t / 60.0


@dataclass(frozen=True)
class ResidualRun:
    start_t: int
    end_t: int  # inclusive
    mean_residual_bpm: float  # measured minus predicted, averaged over the run (signed)


def smooth_power(power: dict[int, int], tau_s: int) -> dict[int, float]:
    """Exponential smoothing on a per-second grid from second 0 (start at rest, P~=0) to the last
    power sample. Missing seconds count as 0 W, as a paused or coasting second is."""
    if not power:
        return {}
    alpha = 1.0 - math.exp(-1.0 / tau_s)
    smoothed: dict[int, float] = {}
    value = 0.0
    for t in range(0, max(power) + 1):
        value += alpha * (power.get(t, 0) - value)
        smoothed[t] = value
    return smoothed


def _solve(matrix: list[list[float]], rhs: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting; None when the system is singular."""
    n = len(rhs)
    m = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-9:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        for r in range(col + 1, n):
            factor = m[r][col] / m[col][col]
            for k in range(col, n + 1):
                m[r][k] -= factor * m[col][k]
    solution = [0.0] * n
    for r in range(n - 1, -1, -1):
        solution[r] = (m[r][n] - sum(m[r][k] * solution[k] for k in range(r + 1, n))) / m[r][r]
    return solution


def _least_squares(rows: list[list[float]], ys: list[float]) -> list[float] | None:
    width = len(rows[0])
    xtx = [[sum(row[i] * row[j] for row in rows) for j in range(width)] for i in range(width)]
    xty = [sum(row[i] * y for row, y in zip(rows, ys, strict=True)) for i in range(width)]
    return _solve(xtx, xty)


def _rmse(ys: list[float], predicted: list[float]) -> float:
    return math.sqrt(sum((y - p) ** 2 for y, p in zip(ys, predicted, strict=True)) / len(ys))


def _r2(ys: list[float], predicted: list[float]) -> float:
    mean = sum(ys) / len(ys)
    ss_tot = sum((y - mean) ** 2 for y in ys)
    if ss_tot == 0:
        return 0.0
    ss_res = sum((y - p) ** 2 for y, p in zip(ys, predicted, strict=True))
    return 1.0 - ss_res / ss_tot


def _trusted_samples(
    hr: dict[int, int], smoothed: dict[int, float], exclude: set[int]
) -> list[tuple[int, float, float]]:
    """(t, hr, P~) for every second the fit may use."""
    if not hr:
        return []
    onset_end = min(hr) + ONSET_EXCLUDE_S
    return [(t, float(hr[t]), smoothed[t]) for t in sorted(hr) if t >= onset_end and t not in exclude and t in smoothed]


def _fit(samples: list[tuple[int, float, float]]) -> tuple[float, float, float] | None:
    if len(samples) < 3:
        return None
    rows = [[1.0, p, t / 60.0] for t, _, p in samples]
    solution = _least_squares(rows, [h for _, h, _ in samples])
    return None if solution is None else (solution[0], solution[1], solution[2])


def fit_activity(
    hr: dict[int, int],
    power: dict[int, int],
    exclude: set[int],
    tau_s: int = DEFAULT_TAU_S,
    residual_bpm: float = DEFAULT_RESIDUAL_BPM,
) -> HrModel | None:
    """Fits the model on one activity's trusted seconds (exclude = seconds other detectors already
    flagged), then refits once without the worst outliers."""
    smoothed = smooth_power(power, tau_s)
    samples = _trusted_samples(hr, smoothed, exclude)
    coefficients = _fit(samples)
    if coefficients is None:
        return None
    a, b, c = coefficients
    kept = [s for s in samples if abs(s[1] - (a + b * s[2] + c * s[0] / 60.0)) <= _OUTLIER_FACTOR * residual_bpm]
    refit = _fit(kept)
    if refit is not None:
        samples, (a, b, c) = kept, refit
    ys = [h for _, h, _ in samples]
    predicted = [a + b * p + c * t / 60.0 for t, _, p in samples]
    return HrModel(a, b, c, tau_s, _r2(ys, predicted), _rmse(ys, predicted), len(samples), "activity")


def fit_pooled(
    activities: list[tuple[dict[int, int], dict[int, int]]],
    target_hr: dict[int, int],
    target_power: dict[int, int],
    target_exclude: set[int],
    tau_s: int = DEFAULT_TAU_S,
) -> HrModel | None:
    """Fits shared b and c across several (hr, power) activities, each with its own intercept
    (the fixed-effects "within" estimator: demean each activity, then fit without an intercept),
    for when the target activity alone is too short or too noisy to fit. The returned intercept
    is the target's own when it has enough trusted seconds, else the mean across activities."""
    groups = []
    for hr, power in activities:
        samples = _trusted_samples(hr, smooth_power(power, tau_s), set())
        if len(samples) >= 3:
            groups.append(samples)
    if not groups:
        return None

    rows, ys = [], []
    for samples in groups:
        n = len(samples)
        mean_h = sum(h for _, h, _ in samples) / n
        mean_p = sum(p for _, _, p in samples) / n
        mean_t = sum(t / 60.0 for t, _, _ in samples) / n
        for t, h, p in samples:
            rows.append([p - mean_p, t / 60.0 - mean_t])
            ys.append(h - mean_h)
    solution = _least_squares(rows, ys)
    if solution is None:
        return None
    b, c = solution

    intercepts = [sum(h - b * p - c * t / 60.0 for t, h, p in samples) / len(samples) for samples in groups]
    target_samples = _trusted_samples(target_hr, smooth_power(target_power, tau_s), target_exclude)
    if len(target_samples) >= _MIN_TARGET_INTERCEPT_SAMPLES:
        # Median, not mean: a long bad stretch no other detector caught must not drag the baseline.
        a = median(h - b * p - c * t / 60.0 for t, h, p in target_samples)
    else:
        a = sum(intercepts) / len(intercepts)

    all_ys, all_predicted = [], []
    for samples, intercept in zip(groups, intercepts, strict=True):
        for t, h, p in samples:
            all_ys.append(h)
            all_predicted.append(intercept + b * p + c * t / 60.0)
    return HrModel(a, b, c, tau_s, _r2(all_ys, all_predicted), _rmse(all_ys, all_predicted), len(all_ys), "recent")


def detect_model_residuals(
    hr: dict[int, int],
    power: dict[int, int],
    model: HrModel,
    residual_bpm: float = DEFAULT_RESIDUAL_BPM,
    min_duration_s: int = DEFAULT_MIN_DURATION_S,
    max_gap_s: int = DEFAULT_MAX_GAP_S,
) -> list[ResidualRun]:
    """Flags stretches where |HR - predicted| exceeds residual_bpm: flagged seconds separated by up
    to max_gap_s are bridged first, then runs shorter than min_duration_s are dropped."""
    smoothed = smooth_power(power, model.tau_s)
    onset_end = min(hr, default=0) + ONSET_EXCLUDE_S
    residuals = {t: hr[t] - model.predict(smoothed[t], t) for t in hr if t >= onset_end and t in smoothed}
    flagged = [t for t, r in residuals.items() if abs(r) > residual_bpm]
    bridged = merge_close_runs(runs_from_seconds(flagged), max_gap_s)
    runs = []
    for start, end in (r for r in bridged if r[1] - r[0] + 1 >= min_duration_s):
        values = [residuals[t] for t in range(start, end + 1) if t in residuals]
        runs.append(ResidualRun(start, end, sum(values) / len(values)))
    return runs


def is_trustworthy(model: HrModel | None, residual_bpm: float = DEFAULT_RESIDUAL_BPM) -> bool:
    return (
        model is not None
        and model.n_samples >= MIN_TRUSTED_SAMPLES
        and model.rmse_bpm <= MAX_RMSE_FRACTION * residual_bpm
    )
