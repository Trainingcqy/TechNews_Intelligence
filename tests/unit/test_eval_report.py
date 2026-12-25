import json

from eval import checks
from eval.cases import Ask, Case, Check
from eval.judge import cited_reports, split_statements
from eval.report import build_report, compare_runs, write_report

_NO_GLOBALS = tuple(check.name for check in checks.GLOBAL_CHECKS)
_ids = iter(range(10**6))


def _write(path, turns=(), judgments=(), retrieval=(), meta=None):
    path.mkdir(parents=True, exist_ok=True)
    for name, records in (("turns", turns), ("judgments", judgments), ("retrieval", retrieval)):
        if records:
            lines = (json.dumps(record, ensure_ascii=False) for record in records)
            (path / f"{name}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if meta is not None:
        (path / "run.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return path


def _turn(case, *, rep=0, turn=0, status="answered", text="", sources=(), evidence=(), searches=(), latency=1000,
          tokens=100):
    return {"case": case, "rep": rep, "turn": turn, "question": "q", "request_id": f"r{next(_ids)}", "status": status,
            "text": text, "sources": list(sources), "evidence": list(evidence), "brief": "brief", "degraded": False,
            "searches": list(searches), "latency_ms": latency, "token_usage": {"total_tokens": tokens},
            "citations": {"cited": {"E1": 1}}}


def _input(turn, key, output):
    """What a judgment records of its request, as far as the selection of judgments reads it."""
    if key == "support":
        statements = split_statements(turn["text"])
        cited = cited_reports(turn, statements)
        return {"statements": [{"index": s.index, "text": s.text, "cites": cited[s.index]} for s in statements]}
    if key == "recheck" and output is not None:
        # The first rounds of these tests list no missing part.
        return {"statements": [{"index": item["index"], "missing": []} for item in output["statements"]]}
    return {}


def _judgment(turn, key, output, cost=None, kind="support", judged=None):
    return {"kind": kind, "case": turn["case"], "rep": turn["rep"], "turn": turn["turn"],
            "request_id": turn["request_id"], "key": key, "input": judged or _input(turn, key, output),
            "output": output, "error": None, "cost_usd": cost}


def _row(report, label):
    for line in report.splitlines():
        cells = [cell.strip() for cell in line.strip("|").split(" | ")]
        if line.startswith("|") and cells[0] == label:
            return cells
    raise AssertionError(f"no row {label!r}")


def _section(report, heading):
    lines = report.split("\n")
    start = lines.index(heading) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines))
    return "\n".join(lines[start:end])


def _fact(qid, groups, **extra):
    return {"id": qid, "category": "fact", "groups": groups, "article_id": 100, **extra}


def _search(*stories):
    return {"step": 1, "index": 0, "name": "search_news", "stories": list(stories), "pool": [], "reranked": None}


def _source(story_id):
    return {"n": 1, "story_id": story_id, "published_at": "2026-11-01"}


def _record(qid, config, stories, pool=(), error=None):
    return {"qid": qid, "config": config, "args": {}, "stories": stories, "pool": list(pool), "reranked": None,
            "latency_ms": 1, "error": error}


def _pooled(story_id, **scores):
    return {"article_id": story_id, "story_id": story_id, "text_score": 0.0, "semantic_score": 0.0,
            "exact_score": 0.0, **scores}


def test_benchmark_report_puts_each_number_in_its_own_row_and_section(tmp_path):
    questions = {
        "A": _fact("A", [[10], [20]], facts=[{"text": "f"}]),
        "B": _fact("B", [[30]]),
        "C": _fact("C", [[40]]),
        "D": _fact("D", [[60]]),
        "F": _fact("F", [[70]]),
        "E": {"id": "E", "category": "entity", "groups": [[50]], "labels": {"50": "subject"}},
        "N": {"id": "N", "category": "none", "subtype": "absent"},
        "N2": {"id": "N2", "category": "none", "subtype": "absent"},
    }
    a = _turn("A", text="X [1]。", sources=[_source(10)], searches=[_search(10)], latency=1000, tokens=100,
              evidence=[{"story_id": 10, "article_id": 100, "level": "summary", "cited": 1}])
    b = _turn("B", text="Y [1]。", sources=[_source(30)], latency=2000, tokens=200)
    c = _turn("C", status="refused", latency=3000, tokens=300)
    d = _turn("D", searches=[_search(60)], latency=4000, tokens=400,
              evidence=[{"story_id": 60, "article_id": 200, "level": "listed"}])
    f = _turn("F", latency=8000, tokens=800)
    n = _turn("N", text="Z [1]。", sources=[_source(5)], latency=5000, tokens=500)
    n2 = [_turn("N2", rep=0, latency=6000, tokens=600), _turn("N2", rep=1, latency=7000, tokens=700)]
    failed = _turn("B", rep=1, status="error", latency=None, tokens=None)
    judgments = [
        _judgment(a, "support", {"statements": [{"index": 0, "factual": True, "supported": True}]}, cost=0.5),
        _judgment(a, "facts", {"facts": [{"index": 0, "stated": True}], "forbidden": []}, cost=0.25, kind="facts",
                  judged={"facts": ["f"], "forbidden": []}),
    ]
    retrieval = [
        _record("A", "product", [10, 11], [_pooled(10, text_score=1.0, semantic_score=1.0)]),
        _record("B", "product", [30], [_pooled(30, semantic_score=1.0)]),
        _record("D", "product", []),
        _record("F", "product", [70]),
        _record("E", "product", [50, 51, 52]),
    ]
    run = _write(tmp_path / "run", [a, b, c, d, f, n, *n2, failed], judgments, retrieval=retrieval,
                 meta={"suite": "benchmark", "commit": "abc", "defect": None, "nested": {"agreement": 0.5}})

    report = build_report(run, questions=questions)

    assert "## 运行条件\n" in report
    assert _row(report, "commit")[1] == "abc"
    assert _row(report, "nested.agreement")[1] == "0.5"

    assert _row(report, "句级支撑率")[1:3] == ["100.0%", "1 / 1"]
    assert _row(report, "金标故事引用率")[1:3] == ["33.3%", "2 / 6"]
    assert _row(report, "误拒率")[1:3] == ["20.0%", "1 / 5"]
    assert _row(report, "误答率")[1:3] == ["33.3%", "1 / 3"]
    assert _row(report, "关键事实召回率")[1:3] == ["100.0%", "1 / 1"]
    assert _row(report, "窗口内来源占比")[1] == "无数据"
    assert _row(report, "句级支撑率")[-1] == "判官" and _row(report, "误答率")[-1] == "代码与判官"
    assert "陈述支撑 2 次" in report
    assert "在 2 道题上共 3 次运行，误答率是 33.3%" in report

    # Funnel: the first group of A reaches every level; D was only listed; the second group of A was in no pool;
    # B, C and F never searched.
    funnel = _section(report, "## 漏斗与失败类别")
    assert _row(funnel, "出现")[1:3] == ["2", "6"]
    assert _row(funnel, "可引用")[1:3] == ["1", "2"]
    assert _row(funnel, "写对")[1:3] == ["1", "1"]
    assert _row(funnel, "读到正文")[3] == "无数据"
    assert _row(funnel, "没有检索")[1] == "3" and _row(funnel, "不在候选池")[1] == "1"
    assert _row(funnel, "只列出未读取")[2] == d["request_id"]
    assert b["request_id"] in _row(funnel, "没有检索")[2] and c["request_id"] in _row(funnel, "没有检索")[2]
    assert funnel.index("没有检索") < funnel.index("不在候选池")

    fact_table = _section(report, "### 单事实")
    assert _row(fact_table, "金标故事引用率")[1:3] == ["33.3%", "2 / 6"]
    assert "误答率" not in fact_table
    unanswerable = _section(report, "### 不可回答")
    assert _row(unanswerable, "误答率")[1:3] == ["33.3%", "1 / 3"]
    assert _row(unanswerable, "对象不在库")[1] == "1"

    # Searches while answering: A and D returned their groups, B, C and F did not search, N and N2 have no gold groups.
    agent = _section(report, "### 回答过程中的检索")
    assert _row(agent, "端到端检索召回率")[1:3] == ["33.3%", "2 / 6"]
    assert _row(agent, "检索次数的中位数")[1] == "0"
    assert _row(agent, "首次命中名次的中位数")[1] == "1"
    assert _row(agent, "没有检索")[1] == "3" and _row(agent, "不在候选池")[1] == "1"

    # Reference searches, alone and against the searches while answering.
    assert _row(_section(report, "#### 产品配置"), "Recall@20")[1:3] == ["66.7%", "4 / 6"]
    channels = _section(report, "### 各路取回情况")
    assert _row(channels, "词面 + 语义")[1] == "1" and _row(channels, "语义")[1] == "1"
    assert "50.0%，即 1 / 2 组" in channels
    assert "没有标注的有 2 个" in channels
    cross = _section(report, "### 检索词与排序的区分")
    assert "| 命中 | 命中 | 1 | 无 |" in cross
    assert "| 命中 | 没有命中 | 2 | 取证模型的检索词或参数 |" in cross
    assert "| 没有命中 | 命中 | 1 |" in cross
    assert "| 没有命中 | 没有命中 | 1 | 召回与排序本身 |" in cross

    status = _section(report, "## 状态与开销")
    assert _row(status, "answered")[1] == "7" and _row(status, "refused")[1] == "1"
    assert _row(status, "error 的次数")[1] == "1"
    assert _row(status, "latency_ms 的中位数")[1] == "4500"
    assert _row(status, "latency_ms 的 P90")[1] == "7300"
    assert _row(status, "total_tokens 的 P90")[1] == "730"
    assert _row(status, "判定的 cost_usd 之和")[1] == "0.7500"


def test_report_of_a_retrieval_only_run(tmp_path):
    questions = {"A": _fact("A", [[10]]), "B": _fact("B", [[20]])}
    pool = [_pooled(10, text_score=1.0)]
    retrieval = [_record("A", "product", [10], pool), _record("B", "product", [5, 20], pool),
                 _record("A", "no_rerank", [10], pool), _record("B", "no_rerank", [], pool, "rerank_failed"),
                 _record("A", "no_semantic", [5], pool)]
    run = _write(tmp_path / "retrieval-run", retrieval=retrieval, meta={"suite": "retrieval"})

    path = write_report(run, questions=questions)
    report = path.read_text(encoding="utf-8")

    assert path == run / "report.md"
    assert "## 主数字" not in report and "## 状态与开销" not in report
    product = _section(report, "#### 产品配置")
    assert _row(product, "MRR")[1:3] == ["0.750", "1.500 / 2"]
    assert _row(product, "Recall@20")[1:3] == ["100.0%", "2 / 2"]
    assert "失败的检索 1 条" in _section(report, "#### 关闭重排")
    assert "失败的检索 0 条" in product
    # Paired with the product configuration over the questions both have: only A, whose rank is unchanged.
    rerank = _section(report, "#### 关闭重排与产品配置的配对差值")
    assert _row(rerank, "MRR")[1] == "+0.000" and _row(rerank, "MRR")[3] == "1"
    semantic = _section(report, "#### 关闭语义路与产品配置的配对差值")
    assert _row(semantic, "Recall@20")[1] == "-100.0%"

    # The retrieval records of another run directory are used when one is named.
    other = _write(tmp_path / "benchmark-run", meta={"suite": "benchmark"})
    assert "### 固定检索词" not in build_report(other, questions=questions)
    assert "### 固定检索词" in build_report(other, questions=questions, retrieval_dir=run)


def _case(case_id, group, check):
    return Case(case_id, group, (Ask("q", checks=(check,)),), skip_global=_NO_GLOBALS)


def _good(turn, earlier):
    return None if turn["text"] == "good" else "wrong | value"


def _behavior_cases():
    return {
        "X": _case("X", "g1", Check("ok", run=_good)),
        "Y": _case("Y", "g2", Check("ok", run=lambda turn, earlier: None)),
        "Z": _case("Z", "g2", Check("judged", rubric="is it?")),
        "W": _case("W", "g2", Check("ok", run=_good)),
        "U": _case("U", "g2", Check("ok", run=_good)),
    }


def _outcome_turns(outcomes):
    """Turns of repetitions: True passes, False fails, None errors."""
    return [_turn(case, rep=rep, text="good" if ok else "bad", status="error" if ok is None else "answered")
            for case, results in outcomes.items() for rep, ok in enumerate(results)]


def test_behavior_report_counts_valid_repetitions_and_lists_failures(tmp_path):
    turns = [*_outcome_turns({"X": [True, False, None], "W": [False, False]}), _turn("Y", rep=0), _turn("Z", rep=0)]
    run = _write(tmp_path / "run", turns)

    report = build_report(run, cases=_behavior_cases())

    scenarios = _section(report, "### 场景")
    assert _row(scenarios, "X")[1:] == ["g1", "1", "2", "0"]
    assert _row(scenarios, "Y")[1:] == ["g2", "1", "1", "0"]
    assert _row(scenarios, "Z")[1:] == ["g2", "0", "0", "1"]
    assert _row(scenarios, "W")[1:] == ["g2", "0", "2", "0"]
    assert _row(report, "全部")[1:3] == ["40.0%", "2 / 5"]
    assert _row(report, "g2")[1:3] == ["33.3%", "1 / 3"]
    failed = _section(report, "### 未通过的断言")
    assert f"| X | 1 | 0 | ok | wrong \\| value | {turns[1]['request_id']} |" in failed
    unstable = _section(report, "### 不稳定的场景")
    assert "| X | 1 / 2 |" in unstable and "| Y |" not in unstable and "| W |" not in unstable


def test_a_rubric_judgment_of_a_reworded_check_is_not_counted(tmp_path):
    cases = {"Z": _behavior_cases()["Z"]}

    def run_of(name, question):
        turn = _turn("Z")
        judged = _judgment(turn, "rubric:judged", {"answer": True, "quote": ""}, kind="rubric",
                           judged={"question": question})
        return _write(tmp_path / name, [turn], [judged])

    fitting, reworded = run_of("fitting", "is it?"), run_of("reworded", "was it?")

    assert _row(_section(build_report(fitting, cases=cases), "### 场景"), "Z")[1:] == ["g2", "1", "1", "0"]
    assert _row(_section(build_report(reworded, cases=cases), "### 场景"), "Z")[1:] == ["g2", "0", "0", "1"]
    against = build_report(fitting, cases=cases, baselines=[reworded])
    assert "| Z | 0 / 0 | 1 / 1 |" in _section(against, "### 与基线 reworded 相比通过次数变化的场景")
    assert "| Z | 1 / 1 | 0 / 0 |" in compare_runs(fitting, reworded, cases=cases)
    assert "| Z | 0 / 0 | 1 / 1 |" in compare_runs(reworded, fitting, cases=cases)


def test_baselines_list_changes_and_scenarios_that_were_clean_in_both(tmp_path):
    behavior = _behavior_cases()
    cases = {"S": behavior["X"], "T": behavior["X"], "U": behavior["U"]}

    def run_of(name, outcomes):
        return _write(tmp_path / name, _outcome_turns(outcomes))

    first = run_of("base1", {"S": [True, True], "T": [True, True], "U": [True, True]})
    second = run_of("base2", {"S": [True, True], "T": [True, False], "U": [True, True]})
    current = run_of("current", {"S": [True, False], "T": [True, False], "U": [True, None]})

    report = build_report(current, cases=cases, baselines=[first, second])

    one = _section(report, "### 与基线 base1 相比通过次数变化的场景")
    assert "| S | 2 / 2 | 1 / 2 |" in one and "| U | 2 / 2 | 1 / 1 |" in one
    changed = _section(report, "### 与基线 base2 相比通过次数变化的场景")
    assert "| S | 2 / 2 | 1 / 2 |" in changed and "| T |" not in changed
    both = _section(report, "### 两个基线都全部通过、本次出现失败的场景")
    assert "| S | 1 / 2 |" in both and "| T |" not in both and "| U |" not in both

    assert "两个基线都全部通过" not in build_report(current, cases=cases, baselines=[first])
    assert "基线 base2" not in build_report(current, cases=cases, baselines=[first, first, second])


def test_compare_runs_takes_second_minus_first(tmp_path):
    questions = {"A": _fact("A", [[10]]), "B": _fact("B", [[20]]), "C": _fact("C", [[30]])}

    def run_of(name, status):
        return _write(tmp_path / name, [_turn(q, status=status) for q in questions])

    report = compare_runs(run_of("first", "refused"), run_of("second", "answered"), questions=questions)

    refusal = _row(report, "误拒率")
    assert refusal[1:4] == ["100.0%", "0.0%", "-100.0%"]
    assert refusal[5:] == ["3", "3", "是"]
    assert _row(report, "金标故事引用率")[4:] == ["0.0% 至 0.0%", "3", "0", "否"]

    cases = _behavior_cases()
    first = _write(tmp_path / "b1", _outcome_turns({"X": [False], "Y": [True], "U": [True, True]}))
    second = _write(tmp_path / "b2", _outcome_turns({"X": [True], "Y": [True], "U": [True, None]}))
    compared = compare_runs(first, second, cases=cases)
    assert _row(compared, "通过率")[1:4] == ["75.0%", "100.0%", "+33.3%"]
    assert "| X | 0 / 1 | 1 / 1 |" in compared and "| U | 2 / 2 | 1 / 1 |" in compared
    assert "| Y |" not in _section(compared, "### 通过次数变化的场景")
    assert "差值是各题差值的平均" in compared

    # A run of a part of the questions is set against the same part of the other run.
    mixed = _write(tmp_path / "mixed", [_turn("A", status="refused"), _turn("B"), _turn("C")])
    part = _write(tmp_path / "part", [_turn("A")])
    assert _row(compare_runs(mixed, part, questions=questions), "误拒率")[1:4] == ["100.0%", "0.0%", "-100.0%"]
    assert _row(compare_runs(part, mixed, questions=questions), "误拒率")[1:4] == ["0.0%", "100.0%", "+100.0%"]
    only_x = _write(tmp_path / "b3", _outcome_turns({"X": [True]}))
    assert _row(compare_runs(first, only_x, cases=cases), "通过率")[1:4] == ["0.0%", "100.0%", "+100.0%"]

    nothing = compare_runs(_write(tmp_path / "e1"), _write(tmp_path / "e2"), questions=questions, cases=cases)
    assert nothing.endswith("差值为第二次减第一次。\n\n没有可比较的记录。\n")


def test_compare_runs_pairs_retrieval_records_of_the_same_config(tmp_path):
    questions = {"A": _fact("A", [[10]]), "B": _fact("B", [[20]])}
    first = _write(tmp_path / "r1", retrieval=[
        _record("A", "product", [10]), _record("B", "product", [5, 20]),
        _record("A", "no_rerank", [10]), _record("B", "no_rerank", [20])])
    second = _write(tmp_path / "r2", retrieval=[_record("A", "product", [5]), _record("B", "product", [20])])

    report = compare_runs(first, second, questions=questions)

    assert "### 关闭重排" not in report
    assert _row(_section(report, "### 产品配置"), "MRR")[1:4] == ["0.750", "0.500", "-0.250"]
