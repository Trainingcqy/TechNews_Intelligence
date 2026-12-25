"""Intervals and paired comparison for evaluation metrics.

A metric maps a question id to one (numerator, denominator) pair per run. The resampling unit is the
question: repeated runs of one question are correlated, so treating runs as independent samples would
understate the interval.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import NormalDist

Metric = Mapping[str, Sequence[tuple[float, float]]]


@dataclass(frozen=True)
class Estimate:
    value: float | None
    low: float | None
    high: float | None
    numerator: float
    denominator: float
    questions: int


@dataclass(frozen=True)
class Difference:
    """The mean over the questions of one run's value minus the other's."""

    value: float | None
    low: float | None
    high: float | None
    questions: int  # those with a value in both runs
    changed: int  # of them, those whose two values differ


def wilson(successes: float, n: float, level: float = 0.95) -> tuple[float, float]:
    z = NormalDist().inv_cdf(1 - (1 - level) / 2)
    p = successes / n
    z2 = z * z
    centre = p + z2 / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    scale = 1 + z2 / n
    return max(0.0, (centre - margin) / scale), min(1.0, (centre + margin) / scale)


def quantile(values: Sequence[float], q: float) -> float | None:
    if not 0 <= q <= 1:
        raise ValueError("q must be within [0, 1]")
    if not values:
        return None
    ordered = sorted(values)
    pos = q * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def cohen_kappa(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    n = len(pairs)
    agree = sum(1 for a, b in pairs if a == b)
    a_yes = sum(1 for a, _ in pairs if a)
    b_yes = sum(1 for _, b in pairs if b)
    # Integer arithmetic keeps the "expected agreement is exactly 1" test free of float error. Empty input
    # lands here too, with chance == n * n == 0.
    chance = a_yes * b_yes + (n - a_yes) * (n - b_yes)
    if chance == n * n:
        return None
    return (agree * n - chance) / (n * n - chance)


def _percentile_interval(draws: Sequence[float], level: float) -> tuple[float | None, float | None]:
    tail = (1 - level) / 2
    return quantile(draws, tail), quantile(draws, 1 - tail)


def estimate(metric: Metric, *, samples: int = 2000, seed: int = 0, level: float = 0.95) -> Estimate:
    numerator = sum(n for pairs in metric.values() for n, _ in pairs)
    denominator = sum(d for pairs in metric.values() for _, d in pairs)
    counted = [pairs for pairs in metric.values() if sum(p[1] for p in pairs) != 0]
    units = [(sum(p[0] for p in pairs), sum(p[1] for p in pairs)) for pairs in counted]
    if not units:
        return Estimate(None, None, None, numerator, denominator, 0)
    value = numerator / denominator
    if len(units) == 1:
        return Estimate(value, None, None, numerator, denominator, 1)
    if all(_is_single_binary(pairs) for pairs in counted):
        low, high = wilson(numerator, len(units), level)
    else:
        low, high = _bootstrap_interval(units, samples, seed, level)
    return Estimate(value, low, high, numerator, denominator, len(units))


def _is_single_binary(pairs: Sequence[tuple[float, float]]) -> bool:
    """Whether a question has one run, which scores 0 or 1 out of 1."""
    return len(pairs) == 1 and tuple(pairs[0]) in ((0, 1), (1, 1))


def _bootstrap_interval(units: Sequence[tuple[float, float]], samples: int, seed: int,
                        level: float) -> tuple[float | None, float | None]:
    """The percentile interval of the ratio of sums over resamples of the questions."""
    rng = random.Random(seed)
    draws = []
    for _ in range(samples):
        picked = rng.choices(units, k=len(units))
        draws.append(sum(n for n, _ in picked) / sum(d for _, d in picked))
    return _percentile_interval(draws, level)


def _question_values(metric: Metric) -> dict[str, float]:
    values = {}
    for qid, pairs in metric.items():
        d = sum(p[1] for p in pairs)
        if d != 0:
            values[qid] = sum(p[0] for p in pairs) / d
    return values


def shared(a: Metric, b: Metric) -> tuple[Metric, Metric]:
    """Both metrics on the questions that have a value in each: those a paired difference is taken over. A run of a
    part of the questions is set against the same part of the other run, not against all of it."""
    keep = _question_values(a).keys() & _question_values(b).keys()
    return {q: a[q] for q in a if q in keep}, {q: b[q] for q in b if q in keep}


def _without_float_error(mean: float) -> float:
    """The mean rounded to 12 places, with -0.0 turned into 0.0. Differences that cancel exactly, such as 1.0 - 0.8
    and 0.6 - 0.8, sum to about -1e-16 in floating point, and a bound of -1e-18 would read as excluding 0."""
    return round(mean, 12) + 0.0


def paired_difference(
    a: Metric, b: Metric, *, samples: int = 2000, seed: int = 0, level: float = 0.95
) -> Difference:
    values_a = _question_values(a)
    values_b = _question_values(b)
    diffs = [values_b[q] - values_a[q] for q in values_a if q in values_b]
    if not diffs:
        return Difference(None, None, None, 0, 0)
    value = _without_float_error(sum(diffs) / len(diffs))
    changed = sum(diff != 0 for diff in diffs)
    if len(diffs) == 1:
        return Difference(value, None, None, 1, changed)

    rng = random.Random(seed)
    draws = [_without_float_error(sum(rng.choices(diffs, k=len(diffs))) / len(diffs)) for _ in range(samples)]
    low, high = _percentile_interval(draws, level)
    return Difference(value, low, high, len(diffs), changed)
