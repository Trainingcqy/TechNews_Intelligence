import math

import pytest

from eval.stats import cohen_kappa, estimate, paired_difference, quantile, wilson


def test_wilson_known_values():
    low, high = wilson(8, 10)
    assert low == pytest.approx(0.4902, abs=1e-4)
    assert high == pytest.approx(0.9433, abs=1e-4)
    low, high = wilson(0, 10)
    assert low == pytest.approx(0, abs=1e-12)
    assert high == pytest.approx(0.2775, abs=1e-4)
    low, high = wilson(10, 10)
    assert high == 1.0
    assert low == pytest.approx(0.7225, abs=1e-4)
    # float error pushes the unclamped bound just outside [0, 1] for these n
    assert wilson(0, 9)[0] == 0.0
    assert wilson(9, 9)[1] == 1.0


def test_quantile_interpolates_on_unsorted_input():
    values = [4, 1, 3, 2]
    assert quantile(values, 0) == 1
    assert quantile(values, 0.5) == 2.5
    assert quantile(values, 0.9) == pytest.approx(3.7)
    assert quantile(values, 1) == 4
    assert quantile([7], 0.9) == 7
    assert quantile([], 0.5) is None
    for bad in (-0.1, 1.1):
        with pytest.raises(ValueError):
            quantile(values, bad)


def test_cohen_kappa():
    # agree 8/10, both raters say yes 5/10 -> chance 0.5 -> (0.8 - 0.5) / 0.5
    balanced = [(True, True)] * 4 + [(True, False)] + [(False, True)] + [(False, False)] * 4
    assert cohen_kappa(balanced) == pytest.approx(0.6)
    # agree 0.6, a says yes 6/10, b says yes 4/10 -> chance 0.48
    skewed = [(True, True)] * 3 + [(True, False)] * 3 + [(False, True)] + [(False, False)] * 3
    assert cohen_kappa(skewed) == pytest.approx(0.12 / 0.52)
    assert cohen_kappa([(True, False), (False, True)]) == -1.0
    assert cohen_kappa([(True, True), (False, False)]) == 1.0
    assert cohen_kappa([(True, False)]) == 0.0
    assert cohen_kappa([(True, True), (True, True)]) is None
    assert cohen_kappa([(False, False)]) is None
    assert cohen_kappa([]) is None


def test_estimate_single_binary_run_uses_wilson():
    metric = {f"q{i}": [(1, 1)] for i in range(8)} | {"q8": [(0, 1)], "q9": [(0, 1)]}
    e = estimate(metric)
    assert e.method == "wilson"
    assert e.value == pytest.approx(0.8)
    assert (e.numerator, e.denominator, e.questions) == (8, 10, 10)
    assert (e.low, e.high) == wilson(8, 10)
    assert (estimate(metric, level=0.5).low, estimate(metric, level=0.5).high) == wilson(8, 10, 0.5)


def test_estimate_value_is_ratio_of_sums_not_mean_of_ratios():
    metric = {"a": [(1, 1)], "b": [(0, 3)], "zero": [(0, 0)]}
    e = estimate(metric)
    assert e.value == 0.25
    assert (e.numerator, e.denominator, e.questions) == (1, 4, 2)
    assert e.method == "bootstrap"
    # resampled ratios are 1 (p=.25), 0.25 (p=.5) or 0 (p=.25); a mean of ratios would give 0.5 for the middle
    assert (e.low, e.high) == (0, 1)
    middle = estimate(metric, level=0.2)
    assert (middle.low, middle.high) == (0.25, 0.25)


def test_estimate_counts_only_binary_single_runs_as_wilson():
    e = estimate({"a": [(2, 2)], "b": [(1, 1)]})
    assert e.method == "bootstrap"


def test_estimate_resamples_questions_not_runs():
    # three questions, five identical runs each: the clustered interval spans the whole range, which
    # is far wider than the interval from treating the 15 runs as independent
    metric = {"a": [(1, 1)] * 5, "b": [(0, 1)] * 5, "c": [(1, 1)] * 5}
    e = estimate(metric)
    assert e.method == "bootstrap"
    assert e.value == pytest.approx(2 / 3)
    assert e.questions == 3
    # a resample of three questions is all-b with probability 1/27 and all-a/c with 8/27
    assert (e.low, e.high) == (0, 1)
    low, high = wilson(10, 15)
    assert high - low < 0.5


def test_estimate_interval_follows_level_and_samples():
    metric = {"a": [(1, 1), (1, 1)], "b": [(0, 1), (0, 1)]}
    wide = estimate(metric, level=0.95)
    narrow = estimate(metric, level=0.2)
    assert (wide.low, wide.high) == (0, 1)
    # ratios are 0 (p=.25), 0.5 (p=.5), 1 (p=.25); the middle 20% is all 0.5
    assert (narrow.low, narrow.high) == (0.5, 0.5)
    one_draw = estimate(metric, samples=1)
    assert one_draw.low is not None
    assert one_draw.low == one_draw.high


def test_estimate_is_deterministic_per_seed():
    metric = {f"q{i}": [((i * 7) % 5, 5 + i % 3), ((i * 3) % 4, 4)] for i in range(15)}
    assert estimate(metric, seed=3) == estimate(metric, seed=3)
    assert estimate(metric, seed=3) != estimate(metric, seed=4)


def test_estimate_degenerate_inputs():
    empty = estimate({})
    assert (empty.value, empty.low, empty.high, empty.questions, empty.method) == (None, None, None, 0, "none")
    assert estimate({"a": [(0, 0)]}).value is None
    single = estimate({"a": [(3, 4), (1, 4)]})
    assert single.value == 0.5
    assert (single.low, single.high) == (None, None)
    assert single.questions == 1


def test_estimate_ignores_zero_denominator_questions_in_sampling():
    metric = {"a": [(1, 1)], "b": [(0, 1)], "c": [(0, 0)], "d": [(0, 0), (0, 0)]}
    e = estimate(metric)
    assert e.questions == 2
    assert e.value == 0.5
    assert e.method == "wilson"
    assert (e.low, e.high) == wilson(1, 2)


def test_paired_difference_uses_per_question_ratio_then_mean():
    a = {
        "q1": [(1, 1), (1, 3)],  # 2/4
        "q2": [(0, 1)],  # 0
        "only_a": [(1, 1)],
        "zero_den": [(0, 0)],
    }
    b = {
        "q1": [(1, 1)],  # 1
        "q2": [(1, 2)],  # 0.5
        "only_b": [(0, 1)],
        "zero_den": [(1, 1)],
    }
    e = paired_difference(a, b)
    assert e.value == pytest.approx(0.5)  # ((1 - .5) + (.5 - 0)) / 2
    assert e.numerator == pytest.approx(1.0)
    assert e.denominator == 2
    assert e.questions == 2
    assert e.method == "bootstrap"


def test_paired_difference_direction_and_constant_shift():
    a = {f"q{i}": [(0, 1)] for i in range(5)}
    b = {f"q{i}": [(1, 4)] for i in range(5)}
    up = paired_difference(a, b)
    assert (up.value, up.low, up.high) == (0.25, 0.25, 0.25)
    down = paired_difference(b, a)
    assert (down.value, down.low, down.high) == (-0.25, -0.25, -0.25)


def test_paired_difference_interval_resamples_question_differences():
    a = {"x": [(0, 1)], "y": [(0, 1)]}
    b = {"x": [(1, 1)], "y": [(0, 1)]}  # differences 1 and 0
    e = paired_difference(a, b)
    assert e.value == 0.5
    # resampled means are 0, 0.5 or 1 with probabilities .25, .5, .25
    assert (e.low, e.high) == (0, 1)
    narrow = paired_difference(a, b, level=0.2)
    assert (narrow.low, narrow.high) == (0.5, 0.5)
    one_draw = paired_difference(a, b, samples=1)
    assert one_draw.low is not None
    assert one_draw.low == one_draw.high


def test_paired_difference_is_deterministic_per_seed():
    a = {f"q{i}": [(i % 3, 3)] for i in range(7)}
    b = {f"q{i}": [((i * 2) % 5, 5)] for i in range(7)}
    assert paired_difference(a, b, seed=1) == paired_difference(a, b, seed=1)
    assert paired_difference(a, b, seed=1) != paired_difference(a, b, seed=2)


def test_paired_difference_is_exactly_zero_where_differences_cancel():
    # Recall@8 of a retrieval run, reranking off minus on: three searches lose their hit and two move by 1.0 - 0.8
    # and 0.6 - 0.8, which floating point leaves as 0.19999999999999996 and -0.20000000000000007. The upper bound
    # came out as -1.8e-18 and was reported as an interval excluding 0.
    on = {"lost1": [(1, 1)], "lost2": [(1, 1)], "lost3": [(1, 1)], "up": [(4, 5)], "down": [(4, 5)]}
    off = {"lost1": [(0, 1)], "lost2": [(0, 1)], "lost3": [(0, 1)], "up": [(5, 5)], "down": [(3, 5)]}
    for i in range(57):
        on[f"same{i}"] = off[f"same{i}"] = [(1, 1)]
    e = paired_difference(on, off)
    assert e.high == 0.0
    assert math.copysign(1.0, e.high) == 1.0


def test_paired_difference_degenerate_inputs():
    none = paired_difference({"a": [(1, 1)]}, {"b": [(1, 1)]})
    assert (none.value, none.low, none.high, none.questions, none.method) == (None, None, None, 0, "none")
    one = paired_difference({"a": [(1, 4)]}, {"a": [(3, 4)]})
    assert one.value == 0.5
    assert (one.low, one.high) == (None, None)
    assert (one.numerator, one.denominator, one.questions) == (0.5, 1, 1)
