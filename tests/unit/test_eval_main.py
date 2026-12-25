from __future__ import annotations

import argparse
from datetime import datetime

import pytest

from eval import __main__ as cli


class _Minute(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 2, 21, 17)


def test_a_new_run_does_not_take_the_directory_of_a_run_started_in_the_same_minute(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(cli, "datetime", _Minute)

    first = cli._run_dir("benchmark", None, None)
    tagged = cli._run_dir("benchmark", None, "defect-one-story")
    with pytest.raises(SystemExit, match="benchmark-20261202-2117 exists"):
        cli._run_dir("benchmark", None, None)

    assert (first.name, tagged.name) == ("benchmark-20261202-2117", "benchmark-20261202-2117-defect-one-story")
    assert first.is_dir() and tagged.is_dir()
    assert cli._run_dir("benchmark", first.name, None) == first
    with pytest.raises(SystemExit, match="no run named benchmark-20261202-2171"):
        cli._run_dir("benchmark", "benchmark-20261202-2171", None)
    assert sorted(path.name for path in (tmp_path / "runs").iterdir()) == [first.name, tagged.name]


def test_the_commands_run_only_under_the_project_venv(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RUNS_DIR", tmp_path / "runs")

    monkeypatch.setattr(cli.sys, "prefix", str(tmp_path))
    with pytest.raises(SystemExit, match="runs only under"):
        cli.main(["compare", "first", "second"])

    monkeypatch.setattr(cli.sys, "prefix", str(cli.EVAL_DIR.parent / ".venv"))
    with pytest.raises(SystemExit, match="no run named first"):
        cli.main(["compare", "first", "second"])


@pytest.mark.parametrize(("condition", "changed"), [
    ("dataset", {"dataset": "rgb"}), ("files_sha256", {"data_text": "[2]"}), ("model", {"model": "other"}),
    ("effort", {"effort": "low"}),
])
def test_a_continued_dataset_run_refuses_other_conditions(tmp_path, monkeypatch, condition, changed):
    monkeypatch.setattr(cli, "RUNS_DIR", tmp_path / "runs")
    data = tmp_path / "data"
    data.mkdir()

    def run(name, dataset="fact_cls", data_text="[1]", **conditions):
        (data / "items.json").write_text(data_text, encoding="utf-8")
        return cli._dataset_run(argparse.Namespace(name=name, tag=None, data=data), dataset,
                                {"model": "judge", "effort": "high", **conditions})

    run_dir = run(None)
    written = (run_dir / cli.RUN_FILE).read_text(encoding="utf-8")

    assert run(run_dir.name) == run_dir
    with pytest.raises(SystemExit, match=condition):
        run(run_dir.name, **changed)

    assert (run_dir / cli.RUN_FILE).read_text(encoding="utf-8") == written
