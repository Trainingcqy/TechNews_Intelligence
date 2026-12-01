from __future__ import annotations

from eval.records import current_judgments


def _judgment(request_id: str, key: str, error: str | None = None, mark: str = "") -> dict:
    return {"request_id": request_id, "key": key, "error": error, "mark": mark}


def test_current_judgments_follow_the_turns_on_record_and_prefer_a_successful_retry():
    turns = [{"request_id": "r1"}, {"request_id": "r2"}]
    judgments = [
        _judgment("r0", "support"),  # of a turn that was rerun since
        _judgment("r1", "support", error="timeout"),
        _judgment("r1", "support", mark="retry"),
        _judgment("r1", "facts", mark="first"),
        _judgment("r1", "facts", error="timeout"),  # a failed retry does not replace a success
        _judgment("r2", "support", error="timeout"),  # failed and never retried: kept, so it shows as failed
    ]

    selected = {(j["request_id"], j["key"]): (j["error"], j["mark"]) for j in current_judgments(iter(judgments), turns)}

    assert selected == {("r1", "support"): (None, "retry"), ("r1", "facts"): (None, "first"),
                        ("r2", "support"): ("timeout", "")}
