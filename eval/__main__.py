"""python -m eval <command>.

run, retrieval, validate and sheets connect to the snapshot database named by --db and refuse any other; judge,
calibrate, report and compare read a run directory only; external and rgb read a dataset from files.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from eval.records import RETRIEVAL_FILE, RUN_FILE

EVAL_DIR = Path(__file__).resolve().parent
RUNS_DIR = EVAL_DIR / "runs"
QUESTIONS_FILE = EVAL_DIR / "benchmark" / "questions.jsonl"
REPS = {"behavior": 5, "benchmark": 3}


def _require_project_venv() -> None:
    """Exit under any interpreter but the one in .venv. Another one can hold packages older than requirements.txt
    asks for: a run then still finishes without an error, and its records do not describe the product."""
    venv = EVAL_DIR.parent / ".venv"
    if Path(sys.prefix).resolve() != venv.resolve():
        raise SystemExit(f"python -m eval runs only under the interpreter in {venv}; this one is {sys.executable}")


def _run_dir(prefix: str, name: str | None, tag: str | None) -> Path:
    """The directory of the run named by --name, else the new directory of a run named after the minute it starts.
    Creating that directory here is what keeps two runs started in the same minute from sharing it."""
    if name:
        return RUNS_DIR / name
    run_dir = RUNS_DIR / "-".join(part for part in (prefix, datetime.now().strftime("%Y%m%d-%H%M"), tag) if part)
    try:
        run_dir.mkdir(parents=True)
    except FileExistsError:
        raise SystemExit(f"a run named {run_dir.name} exists: continue it with --name, or give the new run "
                         f"a --tag") from None
    return run_dir


def _existing_run_dir(name: str) -> Path:
    run_dir = RUNS_DIR / name
    if not run_dir.is_dir():
        raise SystemExit(f"no run named {name} under {RUNS_DIR}")
    return run_dir


def _prefixes(only: str | None) -> list[str] | None:
    return [part.strip() for part in only.split(",") if part.strip()] if only else None


def _suite(run_dir: Path) -> str:
    return json.loads((run_dir / RUN_FILE).read_text(encoding="utf-8"))["suite"]


def _loaded(suite: str) -> dict:
    """The questions or the scenarios a suite is judged and reported against, as keyword arguments."""
    from eval import harness

    if suite == "behavior":
        return {"cases": {case.id: case for case in harness.load_behavior()}}
    return {"questions": harness.load_benchmark(QUESTIONS_FILE)[1]}


def _load_runnable(cases: list, snapshot) -> list:
    """The cases whose preconditions hold on the snapshot; the others are printed and left out."""
    from common.db import db_cursor
    from eval import checks

    kept = []
    with db_cursor() as (_, cur):
        for case in cases:
            unmet = checks.fetch_unmet(case, cur, snapshot)
            if unmet:
                print(f"{case.id} not run: {'; '.join(unmet)}")
            else:
                kept.append(case)
    return kept


def _run(args: argparse.Namespace) -> int:
    from eval import defects, harness, snapshot

    # The snapshot is reached through a tunnel, where opening a connection takes far longer than a query. A turn runs
    # several tool calls at once, so twice the workers stay open.
    snap = snapshot.connect(args.db, idle_connections=2 * args.workers)
    if args.suite == "behavior":
        cases = _load_runnable(harness.load_behavior(), snap)
    else:
        cases = harness.load_benchmark(QUESTIONS_FILE)[0]
    reps = args.reps or REPS[args.suite]
    run_dir = _run_dir(args.suite, args.name, args.tag)
    harness.write_run_meta(run_dir, suite=args.suite, snapshot=snap, reps=reps, workers=args.workers,
                           defect=args.defect)
    with defects.injected(args.defect):
        counts = harness.run_cases(cases, snapshot=snap, run_dir=run_dir, reps=reps, workers=args.workers,
                                   only=_prefixes(args.only))
    print(f"{run_dir.name}: {dict(sorted(counts.items()))}")
    return 1 if counts.get("error") else 0


def _retrieval(args: argparse.Namespace) -> int:
    from eval import defects, harness, retrieval, snapshot

    snap = snapshot.connect(args.db)
    questions = harness.load_benchmark(QUESTIONS_FILE)[1]
    run_dir = _run_dir("retrieval", args.name, args.tag)
    harness.write_run_meta(run_dir, suite="retrieval", snapshot=snap, reps=1, workers=1, defect=args.defect)
    with defects.injected(args.defect):
        counts = retrieval.run_reference_searches(questions, snapshot=snap, out_path=run_dir / RETRIEVAL_FILE,
                                                  config=args.config, only=_prefixes(args.only))
    print(f"{run_dir.name} {args.config}: {counts}")
    return 1 if counts["failed"] else 0


def _validate(args: argparse.Namespace) -> int:
    from eval import harness, snapshot

    snap = snapshot.connect(args.db)
    print(f"snapshot {snap.name}: taken at {snap.taken_at.isoformat()}, {snap.articles} retrievable articles")
    try:
        scenarios = harness.load_behavior()
    except ModuleNotFoundError:
        scenarios = []
    runnable = _load_runnable(scenarios, snap)
    print(f"behavior: {len(runnable)} of {len(scenarios)} scenarios can run")
    if not QUESTIONS_FILE.exists():
        return 0
    from common.db import db_cursor
    from eval import gold

    questions = harness.load_benchmark(QUESTIONS_FILE)[1]
    with db_cursor() as (_, cur):
        problems = gold.load_problems(questions, cur, snap)
    for problem in problems:
        print(problem)
    print(f"benchmark: {len(questions)} questions, {len(problems)} problems in the gold")
    return 1 if problems else 0


def _sheets(args: argparse.Namespace) -> int:
    from common.db import db_cursor
    from eval import harness, sheets, snapshot

    snapshot.connect(args.db)
    questions = harness.load_benchmark(QUESTIONS_FILE)[1].values()
    with db_cursor() as (_, cur):
        generated = sheets.gold_sheets(questions, sheets.load_articles(cur))
    out = Path(args.out)
    paths = {category: out / f"{category}.md" for category in generated}
    if args.read:
        _print_sheet_changes(generated, paths)
        return 0
    existing = [str(path) for path in paths.values() if path.exists()]
    if existing:
        # A sheet on disk may hold what a person filled in.
        raise SystemExit(f"not written, these sheets exist: {', '.join(existing)}")
    out.mkdir(parents=True, exist_ok=True)
    for category, path in paths.items():
        path.write_text(generated[category], encoding="utf-8", newline="\n")
        print(path)
    return 0


def _print_sheet_changes(generated: dict[str, str], paths: dict[str, Path]) -> None:
    """Prints what was filled in or changed in each sheet on disk against the sheet generated now."""
    from eval import sheets

    for category, path in paths.items():
        if not path.exists():
            print(f"{path} is missing")
            continue
        for entry, name, before, after in sheets.changes(generated[category], path.read_text(encoding="utf-8")):
            print(f"{entry}\t{name}\t{before!r} -> {after!r}")


def _judge(args: argparse.Namespace) -> int:
    from eval import judge

    run_dir = _existing_run_dir(args.run)
    if json.loads((run_dir / RUN_FILE).read_text(encoding="utf-8")).get("dataset") == "rgb":
        from eval import rgb

        counts = rgb.judge_records(run_dir, model=args.model, effort=args.effort, workers=args.workers,
                                   only=_prefixes(args.only))
    else:
        counts = judge.judge_run(run_dir, model=args.model, effort=args.effort, workers=args.workers,
                                 only=_prefixes(args.only), **_loaded(_suite(run_dir)))
    print(f"{run_dir.name}: {counts}")
    return 1 if counts["failed"] else 0


def _calibrate(args: argparse.Namespace) -> int:
    from eval import calibration

    run_dir = _existing_run_dir(args.run)
    if args.step == "sheet":
        return _write_new_sheet(run_dir, calibration.SHEET_FILE, calibration.write_sheet)
    if args.step == "review":
        return _write_new_sheet(run_dir, calibration.REVIEW_FILE, calibration.write_review)
    run = calibration.perturb_run if args.step == "perturb" else calibration.repeat_run
    counts = run(run_dir, model=args.model, effort=args.effort, workers=args.workers)
    print(f"{run_dir.name}: {counts}")
    return 1 if counts["failed"] else 0


def _write_new_sheet(run_dir: Path, name: str, write: Callable[[Path], Path]) -> int:
    if (run_dir / name).exists():
        # The sheet on disk may hold what a person filled in.
        raise SystemExit(f"not written, {run_dir / name} exists")
    print(write(run_dir))
    return 0


def _dataset_run(args: argparse.Namespace, dataset: str, conditions: dict) -> Path:
    """The directory of a run on a dataset read from files. run.json is written for a new run; a continued run
    has it, and the command must then repeat the dataset, files, model and effort it records."""
    from eval import external, harness

    run_dir = _run_dir("external", args.name, args.tag or dataset.replace("_", "-"))
    meta = run_dir / RUN_FILE
    files_sha256 = external.file_hashes(args.data)
    if meta.exists():
        harness.check_conditions(meta, {"dataset": dataset, "files_sha256": files_sha256,
                                        **{key: value for key, value in conditions.items()
                                           if key in ("model", "effort")}})
    else:
        run_dir.mkdir(parents=True, exist_ok=True)
        conditions = {"suite": "external", **harness.code_state(), "dataset": dataset,
                      "files_sha256": files_sha256, **conditions,
                      "started_at": datetime.now(timezone.utc).isoformat()}
        meta.write_text(json.dumps(conditions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return run_dir


def _external(args: argparse.Namespace) -> int:
    from eval import external

    items = external.LOADERS[args.dataset](args.data)
    run_dir = _dataset_run(args, args.dataset, {"model": args.model, "effort": args.effort})
    counts = external.judge_items(items, run_dir / external.RECORDS_FILE, model=args.model, effort=args.effort,
                                  workers=args.workers, only=_prefixes(args.only))
    print(f"{run_dir.name}: {counts}")
    return 1 if counts["failed"] else 0


def _rgb(args: argparse.Namespace) -> int:
    from agent.llm import build_role_model
    from common import script_env
    from eval import harness, rgb

    # The writer's key is in .env. The database that file names is not opened: the writing stage uses none.
    script_env.load_env()
    items = rgb.load(args.data)
    model = build_role_model("final")
    run_dir = _dataset_run(args, "rgb", {"config_sha256": harness.config_hashes(), "model": model.model,
                                         "clock": rgb.CLOCK.isoformat()})
    counts = rgb.run_items(items, run_dir / rgb.RECORDS_FILE, model=model, workers=args.workers,
                           only=_prefixes(args.only))
    print(f"{run_dir.name}: {dict(sorted(counts.items()))}")
    return 1 if counts.get("failed") else 0


def _report(args: argparse.Namespace) -> int:
    from eval import report

    run_dir = _existing_run_dir(args.run)
    suite = _suite(run_dir)
    loaded = {} if suite == "external" else _loaded("benchmark" if suite == "retrieval" else suite)
    path = report.write_report(run_dir, retrieval_dir=_existing_run_dir(args.retrieval) if args.retrieval else None,
                               baselines=[_existing_run_dir(name) for name in args.baseline], **loaded)
    print(path)
    return 0


def _compare(args: argparse.Namespace) -> int:
    from eval import report

    first, second = _existing_run_dir(args.first), _existing_run_dir(args.second)
    suites = {_suite(first), _suite(second)}
    if len(suites) != 1:
        raise SystemExit(f"the runs belong to different suites: {sorted(suites)}")
    suite = suites.pop()
    print(report.compare_runs(first, second, **_loaded("benchmark" if suite == "retrieval" else suite)))
    return 0


def main(argv: list[str] | None = None) -> int:
    _require_project_venv()
    from eval.judge import DEFAULT_MODEL

    parser = argparse.ArgumentParser(prog="python -m eval")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run the behavior scenarios or the benchmark questions on a snapshot")
    run.add_argument("suite", choices=sorted(REPS))
    run.add_argument("--reps", type=int, help="repetitions of each case; 5 for behavior, 3 for benchmark")
    run.add_argument("--workers", type=int, default=4)
    run.set_defaults(handler=_run)

    retrieval = commands.add_parser("retrieval", help="run the reference searches; calls no language model")
    retrieval.add_argument("--config", default="product",
                           choices=("product", "no_rerank", "no_semantic", "raw_question"))
    retrieval.set_defaults(handler=_retrieval)

    for command in (run, retrieval):
        command.add_argument("--db", required=True, help="the snapshot database")
        command.add_argument("--only", help="case ids or id prefixes, separated by commas")
        command.add_argument("--defect", help="a named defect of eval/defects.py")
        command.add_argument("--name", help="continue the run of this name")
        command.add_argument("--tag", help="suffix of the name of a new run")

    validate = commands.add_parser("validate", help="check preconditions and gold on a snapshot; read-only")
    validate.add_argument("--db", required=True)
    validate.set_defaults(handler=_validate)

    sheets = commands.add_parser("sheets", help="write the sheets on which a person confirms the gold; read-only")
    sheets.add_argument("--db", required=True)
    sheets.add_argument("--out", required=True, help="the directory of the sheets")
    sheets.add_argument("--read", action="store_true", help="print what was filled in or changed in the sheets")
    sheets.set_defaults(handler=_sheets)

    judge = commands.add_parser("judge", help="send a run to the judge: its turns, or the open replies of an rgb run")
    judge.add_argument("run")
    judge.add_argument("--only", help="case ids or id prefixes, separated by commas")
    judge.set_defaults(handler=_judge)

    calibrate = commands.add_parser("calibrate", help="calibrate the support judgment on the records of a run")
    calibrate.add_argument("run")
    calibrate.add_argument("step", choices=("perturb", "repeat", "sheet", "review"),
                           help="perturb and repeat call the judge; sheet writes the blind sheet, review the sheet of "
                                "its entries that differ from the judge")
    calibrate.set_defaults(handler=_calibrate)

    external = commands.add_parser("external", help="send a dataset labelled by other people to the judge")
    external.add_argument("dataset", choices=("fact_cls",))
    external.set_defaults(handler=_external)

    rgb = commands.add_parser("rgb", help="send the questions of RGB with its documents to the writer")
    rgb.add_argument("--workers", type=int, default=4)
    rgb.set_defaults(handler=_rgb)

    for command in (external, rgb):
        command.add_argument("--data", required=True, help="the folder of the dataset files")
        command.add_argument("--only", help="item ids or id prefixes, separated by commas")
        command.add_argument("--name", help="continue the run of this name")
        command.add_argument("--tag", help="suffix of the name of a new run")

    for command in (judge, calibrate, external):
        command.add_argument("--model", default=DEFAULT_MODEL)
        command.add_argument("--effort", default="high")
        command.add_argument("--workers", type=int, default=4)

    report = commands.add_parser("report", help="write report.md of a run")
    report.add_argument("run")
    report.add_argument("--retrieval", help="the retrieval run to report beside a benchmark run")
    report.add_argument("--baseline", action="append", default=[], help="an earlier behavior run to compare with")
    report.set_defaults(handler=_report)

    compare = commands.add_parser("compare", help="compare two runs of the same suite question by question")
    compare.add_argument("first")
    compare.add_argument("second")
    compare.set_defaults(handler=_compare)

    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        return args.handler(args)
    except KeyboardInterrupt:
        print("interrupted: the records written so far are kept, and running the command again goes on from them; "
              "run and retrieval take the run to continue with --name", file=sys.stderr, flush=True)
        # Threads still inside a model call would keep the interpreter from exiting.
        os._exit(130)


if __name__ == "__main__":
    raise SystemExit(main())
