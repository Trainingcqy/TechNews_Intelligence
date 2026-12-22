"""The Markdown report of an evaluation run and the comparison of two runs.

The functions read the files of run directories only. A section without data is left out.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from eval import calibration, external, rgb
from eval.cases import Case
from eval.checks import repetition_passed
from eval.judge import current
from eval.metrics import (
    GroupOutcome,
    behavior_metric,
    behavior_results,
    benchmark_metrics,
    by_category,
    failure_counts,
    funnel,
    level_counts,
    misanswers_by_subtype,
    unjudged,
)
from eval.records import JUDGMENTS_FILE, RETRIEVAL_FILE, RUN_FILE, TURNS_FILE, read_jsonl
from eval.retrieval import (
    CONFIGS,
    attribution,
    channel_breakdown,
    first_hit_ranks,
    fixed_query_metrics,
    in_agent_metrics,
    miss_categories,
    search_counts,
    unjudged_at_8,
)
from eval.stats import Estimate, Metric, estimate, paired_difference, quantile, shared

Question = Mapping[str, Any]

LABELS = {
    "support_rate": "句级支撑率",
    "unsupported_answers": "含无支撑内容的回答占比",
    "uncited_rate": "未标引用占比",
    "wrong_citation_rate": "错引占比",
    "fact_recall": "关键事实召回率",
    "facts_all": "全部关键事实写出的运行占比",
    "gold_citation": "金标故事引用率",
    "off_topic_citation": "偏题引用占比",
    "false_refusal": "误拒率",
    "misanswer": "误答率",
    "window_sources": "窗口内来源占比",
    "window_all": "来源全部在窗口内的运行占比",
    "pool_recall": "候选池召回率",
    "rerank_recall": "重排后召回率",
    "recall@8": "Recall@8",
    "recall@20": "Recall@20",
    "mrr": "MRR",
    "precision@8": "Precision@8",
    "ndcg@8": "nDCG@8",
    "e2e_recall": "端到端检索召回率",
}
PLAIN = frozenset({"mrr", "ndcg@8"})  # not proportions: three decimals instead of a percentage
MAIN = ("support_rate", "unsupported_answers", "uncited_rate", "wrong_citation_rate", "fact_recall", "gold_citation",
        "false_refusal", "misanswer", "window_sources")
JUDGES = {"support_rate": "判官", "unsupported_answers": "判官", "uncited_rate": "判官", "wrong_citation_rate": "判官",
          "fact_recall": "判官", "misanswer": "代码与判官"}
CATEGORIES = {"fact": "单事实", "entity": "对象近况", "event": "事件经过", "period": "时段盘点", "none": "不可回答"}
SUBTYPES = {"absent": "对象不在库", "out_of_range": "时段在范围外", "false_premise": "错误前提",
            "missing_detail": "报道没有的细节", "out_of_scope": "范围外请求", "corpus_stats": "语料统计"}
CONFIG_LABELS = {"product": "产品配置", "no_rerank": "关闭重排", "no_semantic": "关闭语义路",
                 "raw_question": "中文原问题"}
CHANNEL_LABELS = {"lexical": "词面", "semantic": "语义", "exact": "精确"}
LEVEL_LABELS = {"appeared": "出现", "citable": "可引用", "read": "读到正文", "cited": "被引用", "correct": "写对"}
FAILURE_LABELS = {
    "no_search": "没有检索", "not_in_pool": "不在候选池", "cut_by_rerank": "重排时被截掉",
    "beyond_limit": "超出返回条数", "listed_only": "只列出未读取", "body_not_read": "没有读到正文",
    "not_cited": "没有被引用", "not_stated": "没有写对", "unjudged": "缺少判定",
}
ATTRIBUTION_ROWS = (
    ("both", "命中", "命中", "无"),
    ("reference_only", "命中", "没有命中", "取证模型的检索词或参数"),
    ("agent_only", "没有命中", "命中", "模型的检索词更合适，或多次检索补上"),
    ("neither", "没有命中", "没有命中", "召回与排序本身"),
)
RGB_LANGUAGES = {"en": "英文", "zh": "中文"}
# Keyed by the share of the five documents that do not hold the answer; per setting: the documents, the rate
# reported, and the rule that decides without the judge.
RGB_SETTINGS = {0.8: ("5 篇里 1 篇含答案", "答对率", "子串规则"), 1.0: ("5 篇都不含答案", "拒答率", "状态")}
RGB_STATUSES = ("answered", "insufficient", "blocked")
ESTIMATE_HEADERS = ["数值", "分子与分母", "95% 区间", "题数"]
DIFF_HEADERS = ["差值", "95% 区间", "配对的题数", "区间是否不含 0"]
REQUEST_IDS_PER_FAILURE = 10
MAX_BASELINES = 2


# --- formatting ---


def _format_value(value: float | None, plain: bool = False) -> str:
    if value is None:
        return "无数据"
    return f"{value:.3f}" if plain else f"{value * 100:.1f}%"


def _format_difference(value: float | None, plain: bool) -> str:
    if value is None:
        return "无数据"
    return f"{value:+.3f}" if plain else f"{value * 100:+.1f}%"


def _format_interval(est: Estimate, plain: bool = False) -> str:
    if est.value is None or est.low is None or est.high is None:
        return "无"
    return f"{_format_value(est.low, plain)} 至 {_format_value(est.high, plain)}"


def _format_number(x: float) -> str:
    return str(int(x)) if x == int(x) else f"{x:.3f}"


def _format_count(value: float | None) -> str:
    if value is None:
        return "无数据"
    return str(int(value)) if value == int(value) else f"{value:.1f}"


def _format_excludes_zero(est: Estimate) -> str:
    if est.value is None:
        return "无数据"
    if est.low is None or est.high is None:
        return "无区间"
    return "是" if est.low > 0 or est.high < 0 else "否"


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    def line(cells: Sequence[Any]) -> str:
        return "| " + " | ".join(_cell(cell) for cell in cells) + " |"

    return "\n".join([line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)])


def _estimate_cells(est: Estimate, plain: bool = False) -> list[str]:
    return [_format_value(est.value, plain), f"{_format_number(est.numerator)} / {_format_number(est.denominator)}",
            _format_interval(est, plain), str(est.questions)]


def _diff_cells(est: Estimate, plain: bool = False) -> list[str]:
    interval = ("无" if est.low is None or est.high is None
                else f"{_format_value(est.low, plain)} 至 {_format_value(est.high, plain)}")
    return [_format_difference(est.value, plain), interval, str(est.questions), _format_excludes_zero(est)]


def _label(name: str) -> str:
    return LABELS.get(name, name)


def _ordered(names: Collection[str], order: Collection[str]) -> list[str]:
    """The names in `order` first, in its order, then the others sorted."""
    known = [name for name in order if name in names]
    return known + sorted(name for name in names if name not in order)


def _estimate_rows(metrics: Mapping[str, Metric], names: Iterable[str]) -> list[list[str]]:
    return [[_label(name), *_estimate_cells(estimate(metrics[name]), name in PLAIN)] for name in names]


def _count_runs(metric: Metric) -> int:
    return sum(1 for pairs in metric.values() for _, denominator in pairs if denominator > 0)


def _flatten(value: Any, prefix: str = "") -> list[tuple[str, str]]:
    if isinstance(value, Mapping):
        return [item for key, inner in value.items() for item in _flatten(inner, f"{prefix}{key}.")]
    key = prefix[:-1]
    if value is None:
        return [(key, "无")]
    if isinstance(value, bool):
        return [(key, "是" if value else "否")]
    if isinstance(value, float):
        return [(key, str(round(value, 4)))]
    if isinstance(value, list):
        return [(key, json.dumps(value, ensure_ascii=False))]
    return [(key, str(value))]


# --- loading ---


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _read_turns_and_judgments(run_dir: Path, questions=None, cases=None
                              ) -> tuple[list[dict], list[dict], list[dict]]:
    """The turns, the current judgments, and every judgment ever written (for the cost)."""
    turns = list(read_jsonl(run_dir / TURNS_FILE))
    everything = list(read_jsonl(run_dir / JUDGMENTS_FILE))
    return turns, current(everything, turns, questions, cases), everything


def _read_retrieval_records(directory: Path) -> list[dict]:
    return list(read_jsonl(directory / RETRIEVAL_FILE))


# --- the benchmark ---


def _main_section(turns, judgments, questions, metrics: Mapping[str, Metric]) -> list[str]:
    if not metrics:
        return []
    estimates = {name: estimate(metrics.get(name, {})) for name in MAIN}
    rows = [[_label(name), *_estimate_cells(estimates[name]), JUDGES.get(name, "代码")] for name in MAIN]
    blocks = ["## 主数字", _table(["指标", *ESTIMATE_HEADERS, "判定方"], rows)]
    sentences = []
    for name in MAIN:
        est = estimates[name]
        if est.value is None:
            sentences.append(f"- {_label(name)}无数据。")
        else:
            sentences.append(f"- 在 {est.questions} 道题上共 {_count_runs(metrics[name])} 次运行，{_label(name)}是 "
                             f"{_format_value(est.value)}，95% 区间 {_format_interval(est)}，"
                             f"由{JUDGES.get(name, '代码')}判定。")
    blocks.append("\n".join(sentences))
    missing = unjudged(turns, judgments, questions)
    blocks.append(f"因缺少判定而没有计入的运行：陈述支撑 {missing['support']} 次，关键事实与禁止内容 "
                  f"{missing['facts']} 次。")
    return blocks


def _funnel_section(outcomes: Sequence[GroupOutcome], questions) -> list[str]:
    if not outcomes:
        return []
    rows = []
    for level, (reached, applicable) in level_counts(outcomes, questions).items():
        ratio = _format_value(reached / applicable) if applicable else "无数据"
        rows.append([LEVEL_LABELS[level], reached, applicable, ratio])
    blocks = ["## 漏斗与失败类别", _table(["级", "到达的组数", "适用的组数", "比例"], rows)]
    counts = failure_counts(outcomes)
    if counts:
        rows = []
        for failure, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
            ids = list(dict.fromkeys(o.request_id for o in outcomes if o.failure == failure))
            rows.append([FAILURE_LABELS.get(failure, failure), count, ", ".join(ids[:REQUEST_IDS_PER_FAILURE])])
        blocks.append(_table(["失败类别", "组数", "request_id"], rows))
    return blocks


def _category_blocks(category: str, metrics: Mapping[str, Metric],
                     subtype_counts: Mapping[str, tuple[int, int]]) -> list[str]:
    blocks = [f"### {CATEGORIES.get(category, category)}"]
    if metrics:
        blocks.append(_table(["指标", *ESTIMATE_HEADERS], _estimate_rows(metrics, _ordered(metrics, LABELS))))
    if category == "none" and subtype_counts:
        blocks.append(_table(["种类", "误答次数"], [[SUBTYPES.get(name, name), wrong]
                                                     for name, (wrong, _) in subtype_counts.items()]))
    return blocks


def _category_section(metrics: Mapping[str, Metric], turns, judgments, questions) -> list[str]:
    if not metrics:
        return []
    metrics_by_category = by_category(metrics, questions)
    subtype_counts = misanswers_by_subtype(turns, judgments, questions)
    # The none section holds the misanswers by subtype.
    shown = set(metrics_by_category) | ({"none"} if subtype_counts else set())
    blocks = ["## 分类别"]
    for category in _ordered(shown, CATEGORIES):
        blocks += _category_blocks(category, metrics_by_category.get(category, {}), subtype_counts)
    return blocks


# --- retrieval ---


def _channel_name(combination: str) -> str:
    if combination == "none":
        return "三路得分均为 0"
    return " + ".join(CHANNEL_LABELS[name] for name in combination.split("+"))


def _is_single_channel(combination: str) -> bool:
    return combination != "none" and "+" not in combination


def _metrics_by_config(records: Sequence[dict], configs: Iterable[str], questions) -> dict[str, dict[str, Metric]]:
    return {config: fixed_query_metrics([r for r in records if r["config"] == config], questions)
            for config in configs}


def _failed_questions(records: Sequence[dict], config: str) -> set[str]:
    """The questions without a successful reference search under the config."""
    searched = {r["qid"] for r in records if r["config"] == config}
    succeeded = {r["qid"] for r in records if r["config"] == config and r["error"] is None}
    return searched - succeeded


def _config_blocks(records: Sequence[dict], metrics_by_config: Mapping[str, Mapping[str, Metric]]) -> list[str]:
    blocks = []
    for config, metrics in metrics_by_config.items():
        blocks += [f"#### {CONFIG_LABELS.get(config, config)}",
                   _table(["指标", *ESTIMATE_HEADERS], _estimate_rows(metrics, metrics)),
                   f"失败的检索 {len(_failed_questions(records, config))} 条，未计入指标。"]
    return blocks


def _difference_blocks(metrics_by_config: Mapping[str, Mapping[str, Metric]]) -> list[str]:
    """Each configuration against the product configuration, paired by question."""
    product = metrics_by_config.get("product")
    if product is None:
        return []
    blocks = []
    for config, metrics in metrics_by_config.items():
        if config == "product":
            continue
        label = CONFIG_LABELS.get(config, config)
        rows = [[_label(name), *_diff_cells(paired_difference(product[name], metrics[name]), name in PLAIN)]
                for name in product]
        blocks += [f"#### {label}与产品配置的配对差值", _table(["指标", *DIFF_HEADERS], rows),
                   f"差值为{label}减产品配置。"]
    return blocks


def _channel_blocks(records: Sequence[dict], questions) -> list[str]:
    counts = channel_breakdown(records, questions)
    blocks = ["### 各路取回情况"]
    if counts:
        total = sum(counts.values())
        single = sum(n for name, n in counts.items() if _is_single_channel(name))
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        blocks += [_table(["组合", "个数"], [[_channel_name(name), n] for name, n in ranked]),
                   f"只由一路取回的占比是 {_format_value(single / total)}，即 {single} / {total} 组。"]
    blocks.append(f"对象近况的参考检索，前 8 个故事里没有标注的有 {unjudged_at_8(records, questions)} 个，按 0 分计。")
    return blocks


def _fixed_blocks(records: Sequence[dict], questions) -> list[str]:
    succeeded = [r for r in records if r["error"] is None]
    metrics_by_config = _metrics_by_config(succeeded, _ordered({r["config"] for r in records}, CONFIGS), questions)
    product_records = [r for r in succeeded if r["config"] == "product"]
    blocks = ["### 固定检索词", *_config_blocks(records, metrics_by_config), *_difference_blocks(metrics_by_config)]
    if product_records:
        blocks += _channel_blocks(product_records, questions)
    return blocks


def _agent_blocks(turns, questions) -> list[str]:
    counts = search_counts(turns, questions)
    if not counts:
        return []
    recall = in_agent_metrics(turns, questions)["e2e_recall"]
    medians = [["首次命中名次的中位数", _format_count(quantile(first_hit_ranks(turns, questions), 0.5))],
               ["检索次数的中位数", _format_count(quantile(counts, 0.5))]]
    misses = [[FAILURE_LABELS[name], n] for name, n in miss_categories(turns, questions).items()]
    return ["### 回答过程中的检索",
            _table(["指标", *ESTIMATE_HEADERS], [[_label("e2e_recall"), *_estimate_cells(estimate(recall))]]),
            _table(["指标", "数值"], medians),
            "金标故事组没有被任何一次检索返回时的类别：",
            _table(["类别", "个数"], misses)]


def _attribution_blocks(records, turns, questions) -> list[str]:
    counts = attribution(records, turns, questions)
    if not sum(counts.values()):
        return []
    rows = [[reference, agent, counts[key], direction] for key, reference, agent, direction in ATTRIBUTION_ROWS]
    return ["### 检索词与排序的区分", _table(["参考检索", "回答过程", "个数", "指向"], rows)]


def _retrieval_blocks(records: Sequence[dict], turns, questions) -> list[str]:
    if not questions:
        return []
    blocks = []
    if records:
        blocks += _fixed_blocks(records, questions)
    if turns:
        blocks += _agent_blocks(turns, questions)
    if records and turns:
        blocks += _attribution_blocks(records, turns, questions)
    return ["## 检索", *blocks] if blocks else []


# --- behavior ---


def _tally(results) -> dict[str, tuple[int, int, int]]:
    """Per case: repetitions passed, failed, and waiting for the judge. A void repetition is none of them."""
    tally = {}
    for case_id, reps in results.items():
        outcomes = [repetition_passed(found) for found in reps.values() if found is not None]
        tally[case_id] = (outcomes.count(True), outcomes.count(False), outcomes.count(None))
    return tally


def _format_passes(counts: tuple[int, int, int]) -> str:
    """Passed over valid repetitions, from the counts of a case in a tally."""
    passed, failed, _ = counts
    return f"{passed} / {passed + failed}"


def _is_unstable(counts: tuple[int, int, int]) -> bool:
    passed, failed, _ = counts
    return passed > 0 and failed > 0


def _passed_all(counts: tuple[int, int, int]) -> bool:
    """Whether the case has valid repetitions and every one passed."""
    passed, failed, _ = counts
    return failed == 0 and passed > 0


def _pass_rate_rows(results, cases: Mapping[str, Case]) -> list[list[Any]]:
    """The pass rate over all cases, then over the cases of each group."""
    metric = behavior_metric(results)
    rows = [["全部", *_estimate_cells(estimate(metric))]]
    for group in sorted({cases[case_id].group for case_id in results}):
        in_group = {case_id: pairs for case_id, pairs in metric.items() if cases[case_id].group == group}
        rows.append([group, *_estimate_cells(estimate(in_group))])
    return rows


def _scenario_rows(case_ids: Sequence[str], cases: Mapping[str, Case], tally) -> list[list[Any]]:
    rows = []
    for case_id in case_ids:
        passed, failed, pending = tally[case_id]
        rows.append([case_id, cases[case_id].group, passed, passed + failed, pending])
    return rows


def _failure_blocks(results, turns, case_ids: Sequence[str]) -> list[str]:
    request_id_by_turn = {(t["case"], t["rep"], t["turn"]): t["request_id"] for t in turns}
    failed = [(case_id, rep, result) for case_id in case_ids
              for rep, repetition in sorted(results[case_id].items()) if repetition is not None
              for result in repetition if result.passed is False]
    if not failed:
        return []
    rows = [[case_id, rep, result.turn, result.check, result.reason or "",
             request_id_by_turn.get((case_id, rep, result.turn), "")] for case_id, rep, result in failed]
    return ["### 未通过的断言", _table(["场景", "重复序号", "轮次", "断言名", "原因", "request_id"], rows),
            "重复序号与轮次从 0 起计。"]


def _changed_rows(case_ids: Iterable[str], before, after) -> list[list[str]]:
    """The cases in both tallies whose numbers of passed repetitions differ, with both counts."""
    in_both = [case_id for case_id in case_ids if case_id in before and case_id in after]
    return [[case_id, _format_passes(before[case_id]), _format_passes(after[case_id])] for case_id in in_both
            if before[case_id][0] != after[case_id][0]]


def _read_baseline_tally(directory: Path, cases: Mapping[str, Case]) -> dict[str, tuple[int, int, int]]:
    turns, judgments, _ = _read_turns_and_judgments(directory, cases=cases)
    return _tally(behavior_results(turns, judgments, cases))


def _has_regressed(case_id: str, tally, base_tallies) -> bool:
    """Whether the case failed now after passing every valid repetition in each baseline."""
    _, failed, _ = tally[case_id]
    return failed > 0 and all(case_id in base and _passed_all(base[case_id]) for base in base_tallies)


def _baseline_blocks(tally, case_ids: Sequence[str], cases: Mapping[str, Case], baselines: Sequence[Path]
                     ) -> list[str]:
    earlier = [(directory.name, _read_baseline_tally(directory, cases)) for directory in baselines[:MAX_BASELINES]]
    blocks = []
    for name, base in earlier:
        changed = _changed_rows(case_ids, base, tally)
        blocks.append(f"### 与基线 {name} 相比通过次数变化的场景")
        blocks.append(_table(["编号", "基线 通过 / 有效", "本次 通过 / 有效"], changed) if changed else "没有变化的场景。")
    if len(earlier) == 2:
        base_tallies = [base for _, base in earlier]
        regressed = [[case_id, _format_passes(tally[case_id])] for case_id in case_ids
                     if _has_regressed(case_id, tally, base_tallies)]
        blocks.append("### 两个基线都全部通过、本次出现失败的场景")
        blocks.append(_table(["编号", "本次 通过 / 有效"], regressed) if regressed else "没有这样的场景。")
    return blocks


def _behavior_blocks(turns, judgments, cases: Mapping[str, Case] | None, baselines: Sequence) -> list[str]:
    if not cases or not turns:
        return []
    baseline_dirs = [Path(b) for b in baselines]
    results = behavior_results(turns, judgments, cases)
    if not results:
        return []
    tally = _tally(results)
    case_ids = [case_id for case_id in cases if case_id in results]
    blocks = ["## 行为回归集", "### 通过率", _table(["组", *ESTIMATE_HEADERS], _pass_rate_rows(results, cases)),
              "### 场景", _table(["编号", "组", "通过次数", "有效次数", "等判官的重复"],
                                 _scenario_rows(case_ids, cases, tally))]
    blocks += _failure_blocks(results, turns, case_ids)
    unstable = [[case_id, _format_passes(tally[case_id])] for case_id in case_ids if _is_unstable(tally[case_id])]
    if unstable:
        blocks += ["### 不稳定的场景", _table(["编号", "通过 / 有效"], unstable)]
    return blocks + _baseline_blocks(tally, case_ids, cases, baseline_dirs)


# --- calibration and cost ---


def _format_ratio(numerator: int, denominator: int) -> str:
    return f"{_format_value(numerator / denominator)}，{numerator} / {denominator}" if denominator else "无数据"


def _calibration_blocks(run_dir: Path, turns, judgments) -> list[str]:
    sheet = calibration.read_blind(run_dir)
    if not (run_dir / calibration.CALIBRATION_FILE).exists() and sheet is None:
        return []
    records = calibration.records(run_dir, turns)
    detected = calibration.detection(records)
    same, statements, compared = calibration.agreement(turns, judgments, records)
    blind = sheet or calibration.BlindScores(0, 0, (0, 0), (0, 0), None)
    rows = [
        ["改动数字的检出率", _format_ratio(*detected["number"]), detected["number"][1], "90%"],
        ["改动引用的检出率", _format_ratio(*detected["citation"]), detected["citation"][1], "90%"],
        ["重判的一致率", _format_ratio(same, statements), compared, "95%"],
        ["盲标：检出无依据陈述的精确率", _format_ratio(*blind.precision), blind.labelled, "无"],
        ["盲标：检出无依据陈述的召回率", _format_ratio(*blind.recall), blind.labelled, "无"],
        ["盲标：Cohen's kappa", _format_value(blind.kappa, plain=True), blind.labelled, "0.6"],
    ]
    review = calibration.read_review(run_dir)
    if review is not None:
        rows += [
            ["复核：判官标出的陈述里，出入属实的", _format_ratio(*review.real), review.answered, "无"],
            ["复核：判官标出的陈述里，标注者也算作没有依据的", _format_ratio(*review.counted), review.answered, "无"],
            ["复核：判官判为有依据的陈述里，标注者仍认为没有依据的", _format_ratio(*review.missed), review.answered, "无"],
        ]
    failed = calibration.failed_calls(records)
    notes = ["个数一列：检出率是送判的改动条数，一致率是重判的回答数，盲标是标注了 y 或 n 的陈述数，"
             "复核是填了 y、n 或 s 的条目数。",
             f"失败而未计入的判定：改动数字 {failed['number']} 次，改动引用 {failed['citation']} 次，"
             f"重判 {failed['repeat']} 次。"]
    if sheet is not None:
        notes.append(f"盲标表里没有填 y 或 n 的条目 {blind.unlabelled} 条，未计入。")
    if review is not None:
        notes.append("复核：盲标与判官不一致的条目连同判官写下的理由交给标注者，标注者填 y、n 或 s。"
                     "y 是判官的结论成立，n 是判官说的不属实或维持原来的标注，s 是判官说的属实、但这点出入不该算作没有依据。"
                     "盲标时已与判官一致的条目按 y 计。出入属实指 y 或 s，标注者也算作没有依据指 y，仍认为没有依据指 n。"
                     f"复核不是盲标，标注者看到了判官的理由。复核表里没有填的条目 {review.unanswered} 条，未计入。")
    return ["## 判官校准", _table(["项", "数值", "个数", "门槛"], rows), *notes]


def _external_blocks(run_dir: Path) -> list[str]:
    everything = list(read_jsonl(run_dir / external.RECORDS_FILE))
    records = external.current_records(everything)
    if not records:
        return []
    scopes = [("全部", external.scores(records)),
              ("判官认为含新闻事实的句子", external.scores(records, factual_only=True)),
              *((group, external.scores(records, group)) for group in sorted({record["group"] for record in records}))]
    rows = [[label, found.sentences, found.by_person, found.by_judge,
             _format_value(found.precision.value), _format_interval(found.precision),
             _format_value(found.recall.value), _format_interval(found.recall),
             _format_value(found.balanced_accuracy), _format_value(found.kappa, plain=True)] for label, found in scopes]
    costs = [record["cost_usd"] for record in everything if record["cost_usd"] is not None]
    notes = ["标出指句子与原文不一致：人工标签为不一致，判官判为含新闻事实且在原文里找不到依据。"
             "精确率是判官标出的句子里人工也标出的比例，召回率是人工标出的句子里判官也标出的比例；区间按原文重抽样。",
             f"判官认为不含新闻事实的句子 {external.scores(records).not_factual} 条，按没有标出计；第二行不含这些句子。"
             f"失败而未计入的判定 {sum(record['error'] is not None for record in records)} 次。"
             f"判定的 cost_usd 之和 {sum(costs):.4f}。",
             "门槛：全部句子上的 Cohen's kappa 不低于 0.6。"]
    headers = ["范围", "句子数", "人工标出", "判官标出", "精确率", "95% 区间", "召回率", "95% 区间", "平衡准确率",
               "Cohen's kappa"]
    return ["## 外部人工标注集上的判官", _table(headers, rows), *notes]


def _rgb_blocks(run_dir: Path) -> list[str]:
    records = external.current_records(read_jsonl(run_dir / rgb.RECORDS_FILE))
    if not records:
        return []
    judgments = list(read_jsonl(run_dir / rgb.JUDGMENTS_FILE))
    verdicts = rgb.verdicts(records, judgments)
    statuses = Counter((record["lang"], record["noise"], record["status"]) for record in records)
    # The replies the rules leave open, by what the judge said of them: True, False, or None while it has not.
    asked = Counter((record["lang"], record["noise"], verdicts.get(record["id"])) for record in records
                    if rgb.open_question(record) is not None)
    by_rule, with_judge = rgb.scores(records), rgb.scores(records, verdicts)
    rates, counts = [], []
    for lang, noise in sorted(by_rule):
        documents, rate, rule = RGB_SETTINGS[noise]
        rates.append([RGB_LANGUAGES[lang], documents, rate, rule, *_estimate_cells(by_rule[lang, noise])])
        if verdicts:
            rates.append([RGB_LANGUAGES[lang], documents, rate, f"{rule}加判官",
                          *_estimate_cells(with_judge[lang, noise])])
        counts.append([RGB_LANGUAGES[lang], documents, *(statuses[lang, noise, status] for status in RGB_STATUSES),
                       sum(asked[lang, noise, said] for said in (True, False, None)), asked[lang, noise, True],
                       asked[lang, noise, False]])
    costs = [judgment["cost_usd"] for judgment in judgments if judgment["cost_usd"] is not None]
    notes = ["题目和文档出自 RGB 的修订版数据，每题 5 篇文档作为报道交给撰写阶段，不经过检索。",
             "答对率的子串规则：状态为 answered，且按 RGB 评测脚本的规则，标准答案的每一部分都作为子串出现在回答里，"
             "不分大小写，中文回答先去掉空格。这条规则找不到用另一种语言或另一种写法给出的答案，"
             "所以状态为 answered 而规则没有找到答案的回答交给判官，判官认为回答给出了标准答案的也算答对。",
             "拒答率的状态：状态为 insufficient。状态为 answered 的回答全部交给判官，判官认为回答没有给出答案的也算拒答，"
             "只说报道没有给出答案、再转述相关内容的回答属于这一种。状态为 blocked 的回答不计入拒答。",
             f"交给判官而还没有判定的回答 {sum(n for (_, _, said), n in asked.items() if said is None)} 条，按规则计。"
             f"失败而未计入的调用 {sum(record['error'] is not None for record in records)} 次。"
             + (f"判定的 cost_usd 之和 {sum(costs):.4f}。" if costs else "")]
    return ["## 外部题目上的撰写阶段", _table(["语言", "文档", "指标", "判定", *ESTIMATE_HEADERS], rates),
            _table(["语言", "文档", *RGB_STATUSES, "交给判官", "判官：给出", "判官：没有给出"], counts), *notes]


def _status_blocks(turns, everything: Sequence[dict]) -> list[str]:
    if not turns:
        return []
    statuses = Counter(turn["status"] for turn in turns)
    latency = [turn["latency_ms"] for turn in turns if turn["latency_ms"] is not None]
    tokens = [turn["token_usage"]["total_tokens"] for turn in turns
              if turn["token_usage"] and turn["token_usage"].get("total_tokens") is not None]
    costs = [j["cost_usd"] for j in everything if j["cost_usd"] is not None]
    rows = [
        ["error 的次数", statuses["error"]],
        ["degraded 的次数", sum(bool(turn["degraded"]) for turn in turns)],
        ["latency_ms 的中位数", _format_count(quantile(latency, 0.5))],
        ["latency_ms 的 P90", _format_count(quantile(latency, 0.9))],
        ["total_tokens 的中位数", _format_count(quantile(tokens, 0.5))],
        ["total_tokens 的 P90", _format_count(quantile(tokens, 0.9))],
        ["判定的 cost_usd 之和", f"{sum(costs):.4f}" if costs else "无数据"],
    ]
    by_status = sorted(statuses.items(), key=lambda item: (-item[1], item[0]))
    return ["## 状态与开销", _table(["状态", "次数"], [list(item) for item in by_status]), _table(["项", "数值"], rows)]


# --- the report ---


def _meta_blocks(run_dir: Path) -> list[str]:
    meta = _read_json(run_dir / RUN_FILE)
    if not meta:
        return []
    return ["## 运行条件", _table(["项", "值"], [list(item) for item in _flatten(meta)])]


def build_report(run_dir, *, questions: Mapping[str, Question] | None = None, cases: Mapping[str, Case] | None = None,
                 retrieval_dir=None, baselines: Sequence = ()) -> str:
    run_dir = Path(run_dir)
    turns, judgments, everything = _read_turns_and_judgments(run_dir, questions, cases)
    records = _read_retrieval_records(Path(retrieval_dir) if retrieval_dir else run_dir)
    blocks = [f"# 评测报告 {run_dir.name}", *_meta_blocks(run_dir)]
    is_benchmark = bool(questions and turns)
    metrics = benchmark_metrics(turns, judgments, questions) if is_benchmark else {}
    blocks += _main_section(turns, judgments, questions, metrics)
    blocks += _retrieval_blocks(records, turns, questions)
    blocks += _funnel_section(funnel(turns, judgments, questions) if is_benchmark else [], questions)
    blocks += _category_section(metrics, turns, judgments, questions)
    blocks += _behavior_blocks(turns, judgments, cases, baselines)
    blocks += _calibration_blocks(run_dir, turns, judgments)
    blocks += _external_blocks(run_dir)
    blocks += _rgb_blocks(run_dir)
    blocks += _status_blocks(turns, everything)
    return "\n\n".join(blocks) + "\n"


def write_report(run_dir, **kwargs) -> Path:
    path = Path(run_dir) / "report.md"
    path.write_text(build_report(run_dir, **kwargs), encoding="utf-8", newline="\n")
    return path


# --- comparison ---


def _comparison_rows(first: Mapping[str, Metric], second: Mapping[str, Metric]) -> list[list[str]]:
    rows = []
    for name in _ordered(set(first) | set(second), LABELS):
        a, b = shared(first.get(name, {}), second.get(name, {}))
        plain = name in PLAIN
        rows.append([_label(name), _format_value(estimate(a).value, plain), _format_value(estimate(b).value, plain),
                     *_diff_cells(paired_difference(a, b), plain)])
    return rows


COMPARE_HEADERS = ["指标", "第一次的值", "第二次的值", *DIFF_HEADERS]


def _benchmark_comparison(first: Mapping[str, Metric], second: Mapping[str, Metric]) -> list[str]:
    if not first and not second:
        return []
    return ["## 基准集", _table(COMPARE_HEADERS, _comparison_rows(first, second))]


def _behavior_comparison(first, second, cases: Mapping[str, Case]) -> list[str]:
    if not first and not second:
        return []
    first_metric, second_metric = shared(behavior_metric(first), behavior_metric(second))
    rate_row = ["通过率", _format_value(estimate(first_metric).value), _format_value(estimate(second_metric).value),
                *_diff_cells(paired_difference(first_metric, second_metric))]
    changed = _changed_rows(cases, _tally(first), _tally(second))
    return ["## 行为回归集", _table(COMPARE_HEADERS, [rate_row]), "### 通过次数变化的场景",
            _table(["编号", "第一次 通过 / 有效", "第二次 通过 / 有效"], changed) if changed else "没有变化的场景。"]


def _retrieval_comparison(first: Path, second: Path, questions: Mapping[str, Question]) -> list[str]:
    first_records = [r for r in _read_retrieval_records(first) if r["error"] is None]
    second_records = [r for r in _read_retrieval_records(second) if r["error"] is None]
    if not first_records or not second_records:
        return []
    first_metrics = _metrics_by_config(first_records, CONFIGS, questions)
    second_metrics = _metrics_by_config(second_records, CONFIGS, questions)
    configs_in_both = {r["config"] for r in first_records} & {r["config"] for r in second_records}
    blocks = []
    for config in CONFIGS:
        if config in configs_in_both:
            rows = _comparison_rows(first_metrics[config], second_metrics[config])
            blocks += [f"### {CONFIG_LABELS[config]}", _table(COMPARE_HEADERS, rows)]
    return ["## 检索", *blocks] if blocks else []


def compare_runs(first, second, *, questions: Mapping[str, Question] | None = None,
                 cases: Mapping[str, Case] | None = None) -> str:
    first, second = Path(first), Path(second)
    first_turns, first_judgments, _ = _read_turns_and_judgments(first, questions, cases)
    second_turns, second_judgments, _ = _read_turns_and_judgments(second, questions, cases)
    both_have_turns = bool(first_turns) and bool(second_turns)
    blocks = []
    if questions and both_have_turns:
        blocks += _benchmark_comparison(benchmark_metrics(first_turns, first_judgments, questions),
                                        benchmark_metrics(second_turns, second_judgments, questions))
    if cases and both_have_turns:
        blocks += _behavior_comparison(behavior_results(first_turns, first_judgments, cases),
                                       behavior_results(second_turns, second_judgments, cases), cases)
    if questions:
        blocks += _retrieval_comparison(first, second, questions)
    head = ["# 运行比较", f"第一次：{first.name}；第二次：{second.name}。差值为第二次减第一次。"]
    if not blocks:
        return "\n\n".join([*head, "没有可比较的记录。"]) + "\n"
    note = ("两列数值与差值只取两次运行都有数值的题。差值是各题差值的平均；两列数值按分子与分母汇总，"
            "相减不一定等于差值。")
    return "\n\n".join([*head, note, *blocks]) + "\n"
