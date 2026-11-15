"""Scores extraction against a golden set, per event and per field (record 023).

Reports hold ids, codes, dates, numbers, scores, tokens and cost only: never a headline,
evidence, cause or body text.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal

from refinery_watch.db.events import CapacityBasis, NewEventRow, Written
from refinery_watch.extract.prompt import PROMPT_VERSION
from refinery_watch.extract.resolve import Corroborated, KeptRefused, Resolution, Revised
from refinery_watch.extract.schema import ExtractedEvent
from refinery_watch.llm.pricing import EXTRACT_MODEL, GOLDEN_HARD_CAP_USD

Stage = Literal["extracted", "written"]
Field = Literal[
    "unit_code",
    "event_type",
    "capacity_affected_kbd",
    "capacity_basis",
    "start_date",
    "expected_restart_date",
]
FieldRule = Literal["exact", "capacity_5pct", "date_1day"]

CAPACITY_TOLERANCE_SHARE: Final = Decimal("0.05")
CAPACITY_TOLERANCE_FLOOR_KBD: Final = Decimal("0.5")
DATE_TOLERANCE_DAYS: Final = 1
NO_DATE_GAP_DAYS: Final = 10_000
MAX_VALUE_CHARS: Final = 32
CAPACITY_EXACT_SCALE: Final = Decimal("0.1")

FIELD_RULES: Final[tuple[tuple[Field, FieldRule], ...]] = (
    ("unit_code", "exact"),
    ("event_type", "exact"),
    ("capacity_affected_kbd", "capacity_5pct"),
    ("capacity_basis", "exact"),
    ("start_date", "date_1day"),
    ("expected_restart_date", "date_1day"),
)
STAGE_ONE_FIELDS: Final = tuple(f for f, _ in FIELD_RULES if f != "capacity_basis")
RULE_TEXT: Final[Mapping[FieldRule, str]] = {
    "exact": "exact",
    "capacity_5pct": "within 5% or 0.5 kb/d",
    "date_1day": "within 1 day",
}
GOLD_BASIS: Final[Mapping[int, CapacityBasis]] = {1: "stated", 2: "unit_reference"}
WRITTEN_RESOLUTIONS: Final = (Written, Revised, Corroborated, KeptRefused)

Value = str | Decimal | date | None


@dataclass(frozen=True, slots=True)
class GoldEvent:
    refinery_id: str
    unit_code: str
    event_type: str
    capacity_affected_kbd: Decimal | None
    capacity_rule: int
    start_date: date | None
    expected_restart_date: date | None
    confidence: str | None


@dataclass(frozen=True, slots=True)
class GoldArticle:
    id: str
    source_id: str
    published: date
    headline: str
    expected_events: tuple[GoldEvent, ...]


@dataclass(frozen=True, slots=True)
class GoldenSet:
    articles: tuple[GoldArticle, ...]

    @property
    def expected_rows(self) -> int:
        return sum(len(a.expected_events) for a in self.articles)


@dataclass(frozen=True, slots=True)
class PredictedEvent:
    """One model row: the model's event, the row built from it, and what writing it gave."""

    event: ExtractedEvent
    row: NewEventRow | None
    resolution: Resolution | None


@dataclass(frozen=True, slots=True)
class SetScore:
    correct: int
    predicted: int
    expected: int

    @property
    def precision(self) -> float | None:
        return None if self.predicted == 0 else self.correct / self.predicted

    @property
    def recall(self) -> float | None:
        return None if self.expected == 0 else self.correct / self.expected


@dataclass(frozen=True, slots=True)
class FieldScore:
    field: Field
    rule: FieldRule
    predicted: int
    expected: int
    correct: int
    exact: int
    pairs: int
    pair_agree: int
    null_null: int

    @property
    def precision(self) -> float | None:
        return None if self.predicted == 0 else self.correct / self.predicted

    @property
    def recall(self) -> float | None:
        return None if self.expected == 0 else self.correct / self.expected


@dataclass(frozen=True, slots=True)
class FieldMiss:
    article: str
    gold_index: int
    predicted_index: int
    stage: Stage
    field: Field
    gold: str | None
    predicted: str | None


@dataclass(frozen=True, slots=True)
class ArticleScore:
    article: str
    status: str
    expected: int
    extracted: int
    written: int
    matched_extracted: int
    matched_written: int


@dataclass(frozen=True, slots=True)
class GoldenReport:
    prompt_version: str
    model: str
    run_at: datetime
    articles: int
    events_extracted: SetScore
    events_written: SetScore
    refinery: SetScore
    unit: SetScore
    fields_extracted: tuple[FieldScore, ...]
    fields_written: tuple[FieldScore, ...]
    field_misses: tuple[FieldMiss, ...]
    confidence_agreement: tuple[int, int]
    negatives_held: tuple[int, int]
    per_article: tuple[ArticleScore, ...]
    label_conflicts: tuple[str, ...]
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    max_usd: Decimal
    cap_usd: Decimal


@dataclass(frozen=True, slots=True)
class RunFacts:
    """What the run knows beyond the predictions: spend, caps and each article's status."""

    prompt_version: str = PROMPT_VERSION
    model: str = EXTRACT_MODEL
    run_at: datetime | None = None
    statuses: Mapping[str, str] = field(default_factory=dict)
    label_conflicts: tuple[str, ...] = ()
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal(0)
    max_usd: Decimal = GOLDEN_HARD_CAP_USD
    cap_usd: Decimal = GOLDEN_HARD_CAP_USD


def _date(value: object) -> date | None:
    return None if value is None else date.fromisoformat(str(value))


def _decimal(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def parse_golden(data: Mapping[str, Any]) -> GoldenSet:
    """The golden file's articles. Fields the scorer does not use are ignored."""
    articles = []
    for raw in data["articles"]:
        events = tuple(
            GoldEvent(
                refinery_id=str(e["refinery_id"]),
                unit_code=str(e["unit_code"]),
                event_type=str(e["event_type"]),
                capacity_affected_kbd=_decimal(e.get("capacity_affected_kbd")),
                capacity_rule=int(e.get("capacity_rule") or 4),
                start_date=_date(e.get("start_date")),
                expected_restart_date=_date(e.get("expected_restart_date")),
                confidence=e.get("confidence"),
            )
            for e in raw.get("expected_events") or ()
        )
        articles.append(
            GoldArticle(
                id=str(raw["id"]),
                source_id=str(raw["source_id"]),
                published=date.fromisoformat(str(raw["published"])),
                headline=str(raw.get("headline") or ""),
                expected_events=events,
            )
        )
    return GoldenSet(tuple(articles))


def load_golden(path: Path) -> GoldenSet:
    return parse_golden(json.loads(path.read_text(encoding="utf-8")))


def is_written(p: PredictedEvent) -> bool:
    """Stage 2: the document reached outage_event as a row or a source."""
    return p.row is not None and isinstance(p.resolution, WRITTEN_RESOLUTIONS)


def _stage_rows(predicted: Sequence[PredictedEvent], stage: Stage) -> list[PredictedEvent]:
    return list(predicted) if stage == "extracted" else [p for p in predicted if is_written(p)]


def _family(event_type: str) -> str:
    return "restart" if event_type == "restart" else "outage"


def predicted_value(p: PredictedEvent, name: Field, stage: Stage) -> Value:
    e = p.event
    if stage == "extracted":
        if name == "capacity_affected_kbd":
            if not e.capacity_stated_in_text or e.capacity_affected_kbd is None:
                return None
            return Decimal(str(e.capacity_affected_kbd))
        if name == "capacity_basis":
            return None
        value: Value = getattr(e, name)
        return value
    row = p.row
    if row is None:
        return None
    if name == "unit_code":
        if row.whole_plant:
            return "UTIL"
        return e.unit_code if row.refinery_unit_id is not None else None
    if name == "start_date":
        return None if row.start_unknown else row.start_date
    found: Value = getattr(row, name)
    return found


def gold_value(g: GoldEvent, name: Field) -> Value:
    if name == "capacity_basis":
        if g.capacity_rule == 3:
            return "plant_nameplate" if g.capacity_affected_kbd is not None else "not_stated"
        return GOLD_BASIS.get(g.capacity_rule, "not_stated")
    found: Value = getattr(g, name)
    return found


def _gap(a: date | None, b: date | None) -> int:
    if a is None or b is None:
        return NO_DATE_GAP_DAYS
    return abs((a - b).days)


def pair_fields(
    gold: Sequence[GoldEvent], predicted: Sequence[PredictedEvent], *, stage: Stage = "extracted"
) -> list[tuple[int, int]]:
    """Field pairs for one article and stage, as (gold index, predicted index).

    Same refinery and family may pair. Sorted by (unit differs, start date gap, gold index,
    predicted index) and taken greedily, each row at most once.
    """
    options: list[tuple[bool, int, int, int]] = []
    for gi, g in enumerate(gold):
        for pi, p in enumerate(predicted):
            event_type = predicted_value(p, "event_type", stage)
            if p.event.refinery_id != g.refinery_id or _family(str(event_type)) != _family(
                g.event_type
            ):
                continue
            unit = predicted_value(p, "unit_code", stage)
            start = predicted_value(p, "start_date", stage)
            gap = _gap(g.start_date, start if isinstance(start, date) else None)
            options.append((unit != g.unit_code, gap, gi, pi))
    used_gold: set[int] = set()
    used_pred: set[int] = set()
    pairs: list[tuple[int, int]] = []
    for _, _, gi, pi in sorted(options):
        if gi not in used_gold and pi not in used_pred:
            used_gold.add(gi)
            used_pred.add(pi)
            pairs.append((gi, pi))
    return sorted(pairs)


def _match_events(
    gold: Sequence[GoldEvent], predicted: Sequence[PredictedEvent], stage: Stage
) -> int:
    """Strict key matches, one to one. Rows sharing a key pair by closest start date."""
    options: list[tuple[int, int, int]] = []
    for gi, g in enumerate(gold):
        for pi, p in enumerate(predicted):
            key = (
                p.event.refinery_id,
                predicted_value(p, "unit_code", stage),
                predicted_value(p, "event_type", stage),
            )
            if key != (g.refinery_id, g.unit_code, g.event_type):
                continue
            start = predicted_value(p, "start_date", stage)
            options.append((_gap(g.start_date, start if isinstance(start, date) else None), gi, pi))
    used_gold: set[int] = set()
    used_pred: set[int] = set()
    for _, gi, pi in sorted(options):
        if gi not in used_gold and pi not in used_pred:
            used_gold.add(gi)
            used_pred.add(pi)
    return len(used_gold)


def _within(rule: FieldRule, gold: Value, pred: Value) -> bool:
    if rule == "capacity_5pct" and isinstance(gold, Decimal) and isinstance(pred, Decimal):
        bound = max(CAPACITY_TOLERANCE_FLOOR_KBD, CAPACITY_TOLERANCE_SHARE * gold)
        return abs(pred - gold) <= bound
    if rule == "date_1day" and isinstance(gold, date) and isinstance(pred, date):
        return abs((pred - gold).days) <= DATE_TOLERANCE_DAYS
    return gold == pred


def _equal(rule: FieldRule, gold: Value, pred: Value) -> bool:
    if rule == "capacity_5pct" and isinstance(gold, Decimal) and isinstance(pred, Decimal):
        return gold.quantize(CAPACITY_EXACT_SCALE) == pred.quantize(CAPACITY_EXACT_SCALE)
    return gold == pred


def as_text(value: Value) -> str | None:
    if value is None:
        return None
    text = value.isoformat() if isinstance(value, date) else str(value)
    return text[:MAX_VALUE_CHARS]


@dataclass(slots=True)
class _Tally:
    predicted: int = 0
    expected: int = 0
    correct: int = 0
    exact: int = 0
    pairs: int = 0
    pair_agree: int = 0
    null_null: int = 0


def _field_scores(
    golden: GoldenSet,
    predicted: Mapping[str, Sequence[PredictedEvent]],
    stage: Stage,
    misses: list[FieldMiss],
) -> tuple[FieldScore, ...]:
    names = STAGE_ONE_FIELDS if stage == "extracted" else tuple(f for f, _ in FIELD_RULES)
    rules = dict(FIELD_RULES)
    tallies = {name: _Tally() for name in names}
    for article in golden.articles:
        gold = article.expected_events
        rows = _stage_rows(predicted.get(article.id, ()), stage)
        for name in names:
            tally = tallies[name]
            tally.expected += sum(gold_value(g, name) is not None for g in gold)
            tally.predicted += sum(predicted_value(p, name, stage) is not None for p in rows)
        for gi, pi in pair_fields(gold, rows, stage=stage):
            for name in names:
                tally = tallies[name]
                g_value = gold_value(gold[gi], name)
                p_value = predicted_value(rows[pi], name, stage)
                tally.pairs += 1
                both = g_value is not None and p_value is not None
                good = both and _within(rules[name], g_value, p_value)
                if g_value is None and p_value is None:
                    tally.null_null += 1
                    tally.pair_agree += 1
                elif good:
                    tally.correct += 1
                    tally.pair_agree += 1
                    tally.exact += _equal(rules[name], g_value, p_value)
                else:
                    misses.append(
                        FieldMiss(
                            article.id, gi, pi, stage, name, as_text(g_value), as_text(p_value)
                        )
                    )
    return tuple(FieldScore(name, rules[name], **asdict(tallies[name])) for name in names)


def score(
    expected: GoldenSet,
    predicted: Mapping[str, Sequence[PredictedEvent]],
    *,
    facts: RunFacts | None = None,
) -> GoldenReport:
    facts = facts or RunFacts()
    total = expected.expected_rows
    per_article: list[ArticleScore] = []
    refinery_pred: set[tuple[str, str]] = set()
    refinery_gold: set[tuple[str, str]] = set()
    unit_pred: set[tuple[str, str, str | None]] = set()
    unit_gold: set[tuple[str, str, str | None]] = set()
    matched = {"extracted": 0, "written": 0}
    counts = {"extracted": 0, "written": 0}
    agree = pairs_seen = 0
    held = negatives = 0
    for article in expected.articles:
        gold = article.expected_events
        rows = predicted.get(article.id, ())
        written = _stage_rows(rows, "written")
        found = {s: _match_events(gold, _stage_rows(rows, s), s) for s in ("extracted", "written")}
        for s in ("extracted", "written"):
            matched[s] += found[s]
            counts[s] += len(_stage_rows(rows, s))
        refinery_gold |= {(article.id, g.refinery_id) for g in gold}
        refinery_pred |= {(article.id, p.event.refinery_id) for p in written}
        unit_gold |= {(article.id, g.refinery_id, g.unit_code) for g in gold}
        unit_pred |= {
            (article.id, p.event.refinery_id, as_text(predicted_value(p, "unit_code", "written")))
            for p in written
        }
        for gi, pi in pair_fields(gold, written, stage="written"):
            pairs_seen += 1
            row = written[pi].row
            agree += row is not None and row.confidence == gold[gi].confidence
        if not gold:
            negatives += 1
            held += not written
        per_article.append(
            ArticleScore(
                article=article.id,
                status=facts.statuses.get(article.id, "scored"),
                expected=len(gold),
                extracted=len(rows),
                written=len(written),
                matched_extracted=found["extracted"],
                matched_written=found["written"],
            )
        )
    misses: list[FieldMiss] = []
    fields_extracted = _field_scores(expected, predicted, "extracted", misses)
    fields_written = _field_scores(expected, predicted, "written", misses)
    return GoldenReport(
        prompt_version=facts.prompt_version,
        model=facts.model,
        run_at=facts.run_at or datetime.now(UTC),
        articles=len(expected.articles),
        events_extracted=SetScore(matched["extracted"], counts["extracted"], total),
        events_written=SetScore(matched["written"], counts["written"], total),
        refinery=SetScore(
            len(refinery_pred & refinery_gold), len(refinery_pred), len(refinery_gold)
        ),
        unit=SetScore(len(unit_pred & unit_gold), len(unit_pred), len(unit_gold)),
        fields_extracted=fields_extracted,
        fields_written=fields_written,
        field_misses=tuple(misses),
        confidence_agreement=(agree, pairs_seen),
        negatives_held=(held, negatives),
        per_article=tuple(per_article),
        label_conflicts=facts.label_conflicts,
        tokens_in=facts.tokens_in,
        tokens_out=facts.tokens_out,
        cost_usd=facts.cost_usd,
        max_usd=facts.max_usd,
        cap_usd=facts.cap_usd,
    )


def ratio(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _field_lines(scores: Sequence[FieldScore]) -> list[str]:
    lines = [
        "| field | rule | predicted | expected | correct | exact | precision | recall | pairs"
        " | pair agree | null-null |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    lines.extend(
        f"| {s.field} | {RULE_TEXT[s.rule]} | {s.predicted} | {s.expected} | {s.correct}"
        f" | {s.exact} | {ratio(s.precision)} | {ratio(s.recall)} | {s.pairs}"
        f" | {s.pair_agree} | {s.null_null} |"
        for s in scores
    )
    return lines


def _set_line(name: str, s: SetScore) -> str:
    return (
        f"| {name} | {s.predicted} | {s.expected} | {s.correct} | {ratio(s.precision)}"
        f" | {ratio(s.recall)} |"
    )


def render_markdown(report: GoldenReport) -> str:
    lines = [
        f"# Golden set score, {report.prompt_version}, {report.model}",
        "",
        f"Run at {report.run_at.isoformat()}. Articles: {report.articles}.",
        "",
        "## Events",
        "| stage | predicted | expected | matched | precision | recall |",
        "| --- | --- | --- | --- | --- | --- |",
        _set_line("extracted", report.events_extracted),
        _set_line("written", report.events_written),
        "",
        "## Refinery and unit, stage 2 (written)",
        "| set | predicted | expected | matched | precision | recall |",
        "| --- | --- | --- | --- | --- | --- |",
        _set_line("refinery", report.refinery),
        _set_line("unit", report.unit),
        "",
        "## Fields, stage 2 (written)",
        *_field_lines(report.fields_written),
        "",
        "## Fields, stage 1 (extracted)",
        *_field_lines(report.fields_extracted),
        "",
        "## Field misses",
        "| article | gold row | predicted row | stage | field | gold | predicted |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        *(
            f"| {m.article} | {m.gold_index} | {m.predicted_index} | {m.stage} | {m.field}"
            f" | {m.gold or 'null'} | {m.predicted or 'null'} |"
            for m in report.field_misses
        ),
        "",
        "## Articles",
        "| article | status | expected | extracted | written | matched extracted"
        " | matched written |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        *(
            f"| {a.article} | {a.status} | {a.expected} | {a.extracted} | {a.written}"
            f" | {a.matched_extracted} | {a.matched_written} |"
            for a in report.per_article
        ),
        "",
        f"Confidence agreement: {report.confidence_agreement[0]} of"
        f" {report.confidence_agreement[1]} pairs.",
        f"Negatives held: {report.negatives_held[0]} of {report.negatives_held[1]}.",
        "Label conflicts: " + ("; ".join(report.label_conflicts) or "none") + ".",
        f"Tokens: {report.tokens_in} in, {report.tokens_out} out.",
        f"Cost: {report.cost_usd} USD.",
        f"max_usd: {report.max_usd}. cap_usd: {report.cap_usd}.",
    ]
    return "\n".join(lines) + "\n"


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date | datetime):
        return value.isoformat()
    raise TypeError(f"not JSON: {type(value).__name__}")


def _scores(s: SetScore | FieldScore) -> dict[str, object]:
    data = asdict(s)
    data["precision"] = s.precision
    data["recall"] = s.recall
    return data


def render_json(report: GoldenReport) -> str:
    data: dict[str, object] = asdict(report)
    for name in ("events_extracted", "events_written", "refinery", "unit"):
        data[name] = _scores(getattr(report, name))
    for name in ("fields_extracted", "fields_written"):
        data[name] = [_scores(s) for s in getattr(report, name)]
    return json.dumps(data, default=_jsonable, indent=2) + "\n"
