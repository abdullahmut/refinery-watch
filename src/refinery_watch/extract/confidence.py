"""Row confidence from the docs/definitions.md table. The model never sets it."""

from refinery_watch.db.events import CapacityBasis, Confidence, SourceKind


def compute_confidence(
    *,
    source_kind: SourceKind,
    source_tier: int,
    match_score: int,
    unit_named: bool,
    whole_plant: bool,
    capacity_basis: CapacityBasis,
    corroborations: int,
    start_unknown: bool,
    old_start: bool,
) -> Confidence:
    """high, medium or low by the table, then start_unknown caps at medium and old_start forces low.

    unit_named means a refinery_unit row was resolved. corroborations counts the other distinct
    documents on the chain.
    """
    if old_start:
        return "low"
    corroborated = corroborations >= 1
    high = (
        match_score >= 95
        and unit_named
        and capacity_basis == "stated"
        and (source_kind == "company_statement" or corroborated)
    )
    medium = (
        match_score >= 90
        and (unit_named or whole_plant)
        and capacity_basis != "not_stated"
        and source_tier <= 2
        and (source_kind != "regulator" or corroborated)
    )
    found: Confidence = "high" if high else "medium" if medium else "low"
    if start_unknown and found == "high":
        return "medium"
    return found
