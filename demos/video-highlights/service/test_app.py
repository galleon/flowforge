import pytest
from pydantic import ValidationError

from app import SelectIn, select_highlights


def test_selector_prefers_score_but_returns_source_order():
    result = select_highlights(SelectIn(candidates=[
        {"start_s": 30, "end_s": 40, "score": 0.7, "reason": "later"},
        {"start_s": 0, "end_s": 10, "score": 0.9, "reason": "first"},
    ], target_duration_s=20), {}, None)

    assert [segment.source_index for segment in result.segments] == [1, 0]
    assert result.total_duration_s == 20


def test_selector_rejects_overlap_and_out_of_bounds():
    result = select_highlights(SelectIn(candidates=[
        {"start_s": 0, "end_s": 10, "score": 0.9},
        {"start_s": 5, "end_s": 12, "score": 0.8},
        {"start_s": 90, "end_s": 110, "score": 0.7},
    ], target_duration_s=30, source_duration_s=100), {}, None)

    assert len(result.segments) == 1
    assert {item["reason"] for item in result.rejected} == {
        "overlaps a higher-scoring segment", "outside source duration"
    }


def test_candidate_end_must_be_after_start():
    with pytest.raises(ValidationError):
        SelectIn(candidates=[{"start_s": 4, "end_s": 4, "score": 0.5}])
