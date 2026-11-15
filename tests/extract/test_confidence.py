from typing import Any

import pytest

from refinery_watch.db.events import Confidence
from refinery_watch.extract.confidence import compute_confidence

HIGH: dict[str, Any] = {
    "source_kind": "company_statement",
    "source_tier": 1,
    "match_score": 95,
    "unit_named": True,
    "whole_plant": False,
    "capacity_basis": "stated",
    "corroborations": 0,
    "start_unknown": False,
    "old_start": False,
}
MEDIUM: dict[str, Any] = {
    **HIGH,
    "source_kind": "other_media",
    "match_score": 95,
    "capacity_basis": "unit_reference",
    "source_tier": 2,
}


def conf(base: dict[str, Any], **over: Any) -> Confidence:
    return compute_confidence(**{**base, **over})


def test_high_needs_all_four() -> None:
    assert conf(HIGH) == "high"
    assert conf(HIGH, match_score=100) == "high"


@pytest.mark.parametrize(
    "over",
    [
        {"match_score": 85},
        {"unit_named": False, "whole_plant": True},
        {"capacity_basis": "unit_reference"},
        {"source_kind": "other_media"},
    ],
)
def test_high_fails_on_each_condition(over: dict[str, Any]) -> None:
    assert conf(HIGH, **over) != "high"


def test_corroboration_stands_in_for_a_company_statement() -> None:
    assert conf(HIGH, source_kind="anonymous_sources", corroborations=1) == "high"


def test_medium_row() -> None:
    assert conf(MEDIUM) == "medium"
    assert conf(MEDIUM, unit_named=False, whole_plant=True) == "medium"
    assert conf(MEDIUM, capacity_basis="plant_nameplate") == "medium"


@pytest.mark.parametrize(
    "over",
    [
        {"match_score": 85},
        {"unit_named": False, "whole_plant": False},
        {"capacity_basis": "not_stated"},
        {"source_tier": 3},
        {"source_kind": "regulator"},
    ],
)
def test_medium_fails_on_each_condition(over: dict[str, Any]) -> None:
    assert conf(MEDIUM, **over) == "low"


def test_corroborated_regulator_can_be_medium() -> None:
    assert conf(MEDIUM, source_kind="regulator", corroborations=1) == "medium"


def test_regulator_alone_is_low() -> None:
    assert conf(HIGH, source_kind="regulator") == "low"
    assert conf(MEDIUM, source_kind="regulator") == "low"


def test_match_score_85_is_never_above_low() -> None:
    for base in (HIGH, MEDIUM):
        assert conf(base, match_score=85, corroborations=3) == "low"


def test_start_unknown_caps_at_medium() -> None:
    assert conf(HIGH, start_unknown=True) == "medium"
    assert conf(MEDIUM, start_unknown=True) == "medium"
    assert conf(MEDIUM, start_unknown=True, source_tier=3) == "low"


def test_old_start_forces_low() -> None:
    assert conf(HIGH, old_start=True) == "low"
    assert conf(MEDIUM, old_start=True) == "low"
