from __future__ import annotations

from collections import Counter

from eval.behavior.scenarios import SCENARIOS
from eval.cases import Ask
from eval.checks import GLOBAL_CHECKS


def test_the_scenarios_load_with_unique_ids_and_check_names():
    assert not [case_id for case_id, count in Counter(case.id for case in SCENARIOS).items() if count > 1]
    global_names = {check.name for check in GLOBAL_CHECKS}
    for case in SCENARIOS:
        asks = [step for step in case.steps if isinstance(step, Ask)]
        assert asks, case.id
        assert set(case.skip_global) <= global_names, case.id
        for ask in asks:
            # A judgment is stored under the name of its check, so two checks of one turn must not share a name.
            names = [check.name for check in ask.checks]
            assert len(names) == len(set(names)), (case.id, ask.text)
