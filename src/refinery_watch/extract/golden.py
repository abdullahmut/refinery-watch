"""Scores extraction against a golden set, per event and per field (record 023).

Reports hold ids, codes, dates, numbers, scores, tokens and cost only: never a headline,
evidence, cause or body text.
"""

import argparse
import json
import logging
import os
import secrets
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final, Literal

import anthropic
import httpx2
import psycopg
from anthropic.types import Message
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow, dict_row

from refinery_watch.config import ConfigError, anthropic_api_key, refineries_csv_path
from refinery_watch.db.connect import Conn
from refinery_watch.db.events import NewEventRow, Written
from refinery_watch.db.migrate import upgrade
from refinery_watch.db.migrations.params import check_identifier
from refinery_watch.db.seed import load_refineries as seed_refineries
from refinery_watch.db.seed import load_sources
from refinery_watch.extract.matching import DEFAULT_LIMIT, RefineryMatcher
from refinery_watch.extract.pipeline import DocumentResult, extract_document, pending_documents
from refinery_watch.extract.prefilter import build_term_matcher
from refinery_watch.extract.prompt import (
    PROMPT_VERSION,
    DocumentText,
    build_request,
    document_text,
)
from refinery_watch.extract.reference import SourceRef, load_refineries
from refinery_watch.extract.resolve import Corroborated, KeptRefused, Resolution, Revised
from refinery_watch.extract.schema import ExtractedEvent
from refinery_watch.llm.client import (
    CallOutcome,
    CappedClient,
    CapReached,
    LlmRequest,
    MessagesAPI,
    anthropic_api,
    request_bytes,
)
from refinery_watch.llm.pricing import (
    EXTRACT_MAX_TOKENS,
    EXTRACT_MODEL,
    EXTRACT_TIMEOUT_S,
    GOLDEN_HARD_CAP_USD,
    PRICES,
    ZERO_PRICES,
    ModelPrice,
    estimate_usd,
    price_for,
)
from refinery_watch.objects import KEY_PREFIX, ObjectStoreError
from refinery_watch.sources.store import (
    NewDocument,
    RunOutcome,
    Stored,
    finish_run,
    flag_thin_page,
    start_run,
    store_document,
)
from refinery_watch.sources.text import (
    PageText,
    content_sha256,
    decode_html,
    decode_html_with_codec,
    is_thin,
    page_text,
)

Stage = Literal["extracted", "written"]
Field = Literal["unit_code", "event_type", "capacity_affected_kbd", "start_date"]
FieldRule = Literal["exact", "capacity_10pct", "date_1day"]

CAPACITY_TOLERANCE_SHARE: Final = Decimal("0.1")
DATE_TOLERANCE_DAYS: Final = 1
NO_DATE_GAP_DAYS: Final = 10_000
MAX_VALUE_CHARS: Final = 32
CAPACITY_EXACT_SCALE: Final = Decimal("0.1")

FIELD_RULES: Final[tuple[tuple[Field, FieldRule], ...]] = (
    ("unit_code", "exact"),
    ("event_type", "exact"),
    ("capacity_affected_kbd", "capacity_10pct"),
    ("start_date", "date_1day"),
)
RULE_TEXT: Final[Mapping[FieldRule, str]] = {
    "exact": "exact",
    "capacity_10pct": "within 10%",
    "date_1day": "within 1 day",
}
WRITTEN_RESOLUTIONS: Final = (Written, Revised, Corroborated, KeptRefused)

Value = str | Decimal | date | None
ArticleStatus = Literal[
    "scored",
    "fixture missing",
    "duplicate content",
    "thin_page",
    "prefilter_rejected",
    "not run (cap)",
    "no saved outcome",
]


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
    url: str = ""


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
    status: ArticleStatus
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
    statuses: Mapping[str, ArticleStatus] = field(default_factory=dict)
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
                url=str(raw.get("url") or ""),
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
    if rule == "capacity_10pct" and isinstance(gold, Decimal) and isinstance(pred, Decimal):
        return abs(pred - gold) <= CAPACITY_TOLERANCE_SHARE * gold
    if rule == "date_1day" and isinstance(gold, date) and isinstance(pred, date):
        return abs((pred - gold).days) <= DATE_TOLERANCE_DAYS
    return gold == pred


def _equal(rule: FieldRule, gold: Value, pred: Value) -> bool:
    if rule == "capacity_10pct" and isinstance(gold, Decimal) and isinstance(pred, Decimal):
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
    names = tuple(f for f, _ in FIELD_RULES)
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


# --- The runner: a throwaway schema, the production write and extraction path, then a score.

GOLDEN_CANDIDATE_LINE_BYTES: Final = 1000
GOLDEN_APP_ROLE: Final = "refinery_test_app"
LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
LOOPBACK_ADDRESSES: Final = frozenset({"127.0.0.1", "::1"})
ALLOWED_CONNINFO: Final = frozenset(
    {"host", "hostaddr", "port", "dbname", "user", "password"}
    | {"sslmode", "connect_timeout", "application_name"}
)
REDIRECT_ENV: Final = ("PGHOSTADDR", "PGHOST", "PGSERVICE", "PGSERVICEFILE")
REPO_ROOT: Final = Path(__file__).resolve().parents[3]
SOURCES_CSV: Final = REPO_ROOT / "data" / "sources.csv"
DEFAULT_OUT_NAME: Final = "runs"
RESULTS_NAME: Final = "results"
SAVED_NAME: Final = "saved"
PUBLISHED_HOUR: Final = 12
KNOWN_LABEL_CONFLICTS: Final = (
    "g003 labels a whole-plant stop CDU where the prompt says UTIL",
    "g004 row 2 and g010 expect review under the replaced 90-day rule",
    "g010 RHU is not in R0005 major_units",
    "g008 gives 380 against a 395 nameplate",
)
NOT_RUN_CAP: Final[ArticleStatus] = "not run (cap)"
GOLDEN_JOB: Final = "golden_score"

log = logging.getLogger(__name__)


class MaxUsdRefused(ValueError):  # noqa: N818
    """--max-usd is above GOLDEN_HARD_CAP_USD, at or below zero, or not a finite decimal."""


class GoldenRefused(RuntimeError):  # noqa: N818
    """The run was refused before any database or API access. exit_code says how."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


MAX_USD_PLACES: Final = 6


def _refused() -> MaxUsdRefused:
    return MaxUsdRefused(
        f"--max-usd must be a decimal above 0 and at most {GOLDEN_HARD_CAP_USD} USD,"
        f" with at most {MAX_USD_PLACES} decimal places"
    )


def check_max_usd(value: Decimal) -> Decimal:
    """Finite, above 0, at most GOLDEN_HARD_CAP_USD, and no finer than the cost column."""
    if not value.is_finite() or not Decimal(0) < value <= GOLDEN_HARD_CAP_USD:
        raise _refused()
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -MAX_USD_PLACES:
        raise _refused()
    return value


def parse_max_usd(text: str | None) -> Decimal:
    """None gives GOLDEN_HARD_CAP_USD. Nothing can raise the ceiling."""
    if text is None:
        return GOLDEN_HARD_CAP_USD
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        raise _refused() from None
    return check_max_usd(value)


def require_loopback(url: str) -> None:
    """Refuses any database setting that could reach past this machine, before connecting.

    Only sslmode, connect_timeout and application_name may ride along with the address.
    """
    for name in REDIRECT_ENV:
        if os.environ.get(name):
            raise GoldenRefused(f"{name} is set; unset it to run the golden set", 2)
    try:
        info = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        raise GoldenRefused("GOLDEN_DATABASE_URL is not a valid connection string", 2) from None
    extra = sorted(set(info) - ALLOWED_CONNINFO)
    if extra:
        raise GoldenRefused(f"GOLDEN_DATABASE_URL must not set {', '.join(extra)}", 2)
    if info.get("host") not in LOOPBACK_HOSTS:
        raise GoldenRefused("GOLDEN_DATABASE_URL must name one loopback host", 2)
    hostaddr = info.get("hostaddr")
    if hostaddr is not None and hostaddr not in LOOPBACK_ADDRESSES:
        raise GoldenRefused("GOLDEN_DATABASE_URL hostaddr must be loopback", 2)


def require_loopback_peer[C: psycopg.Connection[DictRow]](conn: C) -> C:
    """Checks where libpq actually connected, and closes the connection if it is not loopback."""
    if conn.info.hostaddr not in LOOPBACK_ADDRESSES:
        conn.close()
        raise GoldenRefused("the database connection is not on loopback", 2)
    return conn


class MemoryStore:
    """A dict-backed RawStore and RawReader, so nothing reaches the object store."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes, content_type: str) -> None:
        if not key.startswith(KEY_PREFIX):
            raise ValueError(f"object key must start with {KEY_PREFIX}")
        self.objects[key] = data

    def get(self, key: str) -> bytes:
        if key not in self.objects:
            raise ObjectStoreError(key, "NoSuchKey")
        return self.objects[key]


def _fixture(fixtures_dir: Path, article: GoldArticle) -> Path:
    return fixtures_dir / f"{article.id}.html"


def _page(path: Path) -> PageText:
    return page_text(decode_html(path.read_bytes(), None))


def _estimate_doc(article: GoldArticle, page: PageText) -> DocumentText:
    source = SourceRef(article.source_id, article.source_id, 1)
    return document_text(0, source, article.headline, page.text, article.published)


def _bound(doc: DocumentText) -> int:
    return request_bytes(build_request(doc, [])) + DEFAULT_LIMIT * GOLDEN_CANDIDATE_LINE_BYTES


def pre_run_estimate(docs: Sequence[DocumentText], prices: Mapping[str, ModelPrice]) -> Decimal:
    """A pessimistic bound for every call, with a fixed allowance for the candidate lines."""
    price = price_for(EXTRACT_MODEL, prices)
    return sum((estimate_usd(_bound(doc), EXTRACT_MAX_TOKENS, price) for doc in docs), Decimal(0))


def outcome_json(outcome: CallOutcome) -> dict[str, object]:
    return {
        "status": outcome.status,
        "model": outcome.model,
        "tokens_in": outcome.tokens_in,
        "tokens_out": outcome.tokens_out,
        "cost_usd": str(outcome.cost_usd),
        "cost_estimated": outcome.cost_estimated,
        "output": outcome.output.model_dump(mode="json") if outcome.output else None,
        "raw_output": outcome.raw_output,
        "refusal_category": outcome.refusal_category,
        "error": outcome.error,
    }


class ReplayAPI:
    """Serves saved CallOutcome files as API responses, with their saved usage."""

    def __init__(self, replay_dir: Path) -> None:
        self.replay_dir = replay_dir
        self.article: str | None = None

    def path(self, article: str) -> Path:
        return self.replay_dir / f"{article}.json"

    def create(self, **kwargs: object) -> Message:
        if self.article is None:
            raise RuntimeError("no golden article is being replayed")
        saved: dict[str, Any] = json.loads(self.path(self.article).read_text(encoding="utf-8"))
        status = saved["status"]
        request = httpx2.Request("POST", "http://127.0.0.1:9/v1/messages")
        if status == "api_error":
            raise anthropic.InternalServerError(
                "replayed api error", response=httpx2.Response(500, request=request), body=None
            )
        if status == "timeout":
            raise anthropic.APITimeoutError(request=request)
        text = saved.get("raw_output")
        stop = {"refused": "refusal", "truncated": "max_tokens"}.get(status, "end_turn")
        details = None
        if stop == "refusal":
            details = {"type": "refusal", "category": saved.get("refusal_category")}
        return Message.model_validate(
            {
                "id": f"replay_{self.article}",
                "type": "message",
                "role": "assistant",
                "model": saved.get("model") or EXTRACT_MODEL,
                "stop_reason": stop,
                "stop_details": details,
                "usage": {
                    "input_tokens": int(saved.get("tokens_in") or 0),
                    "output_tokens": int(saved.get("tokens_out") or 0),
                },
                "content": [] if text is None else [{"type": "text", "text": text}],
            }
        )


class GoldenClient(CappedClient):
    """The capped client, which also saves each outcome and checks the estimate allowance."""

    def __init__(
        self,
        api: MessagesAPI,
        *,
        cap_usd: Decimal,
        eval_run_id: int,
        prices: Mapping[str, ModelPrice],
        save_dir: Path | None,
    ) -> None:
        super().__init__(api, cap_usd=cap_usd, cap_tz="UTC", eval_run_id=eval_run_id, prices=prices)
        self.save_dir = save_dir
        self.article: str | None = None
        self.bound: int | None = None

    def call(
        self,
        conn: Conn,
        request: LlmRequest,
        record: Callable[[CallOutcome], None],
        *,
        fallback: Callable[[CallOutcome, Exception], None] | None = None,
    ) -> CallOutcome:
        if self.bound is not None and request_bytes(request) > self.bound:
            log.warning("article %s request is over its estimate allowance", self.article)
        outcome = super().call(conn, request, record, fallback=fallback)
        self._save(outcome)
        return outcome

    def _save(self, outcome: CallOutcome) -> None:
        """Saves the outcome for replay. A failed write is logged, never fatal to the paid row."""
        if self.save_dir is None or self.article is None:
            return
        try:
            self.save_dir.mkdir(parents=True, exist_ok=True)
            path = self.save_dir / f"{self.article}.json"
            path.write_text(json.dumps(outcome_json(outcome), indent=2), encoding="utf-8")
        except OSError as exc:
            log.warning("could not save the outcome for %s: %s", self.article, type(exc).__name__)


def _admin(url: str) -> psycopg.Connection[DictRow]:
    return require_loopback_peer(psycopg.connect(url, autocommit=True, row_factory=dict_row))


def _open(url: str, schema: str) -> Conn:
    conn = psycopg.connect(
        url,
        row_factory=dict_row,
        autocommit=False,
        application_name="refinery-watch-golden",
        options=f"-c search_path={schema}",
    )
    return require_loopback_peer(conn)


@dataclass(slots=True)
class _Stored:
    article: GoldArticle
    raw_document_id: int | None
    status: ArticleStatus
    bound: int


def _store_articles(
    conn: Conn, store: MemoryStore, golden: GoldenSet, fixtures_dir: Path
) -> list[_Stored]:
    """Stores each article in publication order through the adapters' write path."""
    matcher = build_term_matcher(load_refineries(conn))
    conn.commit()
    run_id = start_run(conn, "golden_store", interval_min=0)
    if run_id is None:
        raise RuntimeError("a golden store run is already going in this schema")
    stored: list[_Stored] = []
    for article in sorted(golden.articles, key=lambda a: (a.published, a.id)):
        path = _fixture(fixtures_dir, article)
        if not path.is_file():
            stored.append(_Stored(article, None, "fixture missing", 0))
            continue
        original = path.read_bytes()
        text, codec = decode_html_with_codec(original, None)
        page = page_text(text)
        at = datetime.combine(article.published, time(PUBLISHED_HOUR), tzinfo=UTC)
        headline = article.headline or page.title or ""
        result = store_document(
            conn,
            store,
            run_id,
            NewDocument(
                source_id=article.source_id,
                url=article.url or f"https://golden.invalid/{article.id}",
                original=original,
                ext="html",
                content_type="text/html",
                content_sha256=content_sha256(page.title, page.text),
                headline=headline,
                body_chars=len(page.text),
                fetched_at=at,
                published=None,
                prefilter_terms=tuple(matcher(headline + "\n" + page.text)),
                charset=codec,
            ),
        )
        bound = _bound(_estimate_doc(article, page))
        if not isinstance(result, Stored):
            stored.append(_Stored(article, None, "duplicate content", bound))
            continue
        status: ArticleStatus = "scored"
        if is_thin(page):
            flag_thin_page(
                conn, result.raw_document_id, article.url, len(page.text), page.image_count
            )
            status = "thin_page"
        elif not matcher(headline + "\n" + page.text):
            status = "prefilter_rejected"
        stored.append(_Stored(article, result.raw_document_id, status, bound))
    finish_run(conn, run_id, RunOutcome("ok", len(golden.articles), len(stored), None))
    return stored


def _predicted(result: DocumentResult) -> list[PredictedEvent]:
    return [PredictedEvent(e.event, e.row, e.resolution) for e in result.events]


@dataclass(slots=True)
class _Extracted:
    predicted: dict[str, list[PredictedEvent]]
    stopped_by_cap: bool


def _extract_all(
    conn: Conn,
    client: GoldenClient,
    replay: ReplayAPI | None,
    store: MemoryStore,
    stored: Sequence[_Stored],
    statuses: dict[str, ArticleStatus],
    run_id: int,
) -> _Extracted:
    refs = load_refineries(conn)
    by_id = {r.id: r for r in refs}
    matcher = RefineryMatcher(refs)
    conn.commit()
    pending = set(pending_documents(conn, PROMPT_VERSION, len(stored) + 1))
    conn.commit()
    predicted: dict[str, list[PredictedEvent]] = {}
    capped = False
    ok = 0
    for item in stored:
        article = item.article.id
        statuses[article] = item.status
        if item.raw_document_id is None or item.raw_document_id not in pending:
            continue
        if capped:
            statuses[article] = NOT_RUN_CAP
            continue
        if replay is not None:
            if not replay.path(article).is_file():
                statuses[article] = "no saved outcome"
                continue
            replay.article = article
        client.article = article
        client.bound = item.bound
        try:
            result = extract_document(
                conn, client, store, matcher, by_id, item.raw_document_id, run_id
            )
        except CapReached:
            capped = True
            statuses[article] = NOT_RUN_CAP
            continue
        ok += result.extraction_ok
        predicted[article] = _predicted(result)
    note = "cap_reached" if capped else None
    finish_run(conn, run_id, RunOutcome("ok", len(pending), ok, note))
    return _Extracted(predicted, capped)


def _spend(conn: Conn, run_id: int) -> tuple[int, int, Decimal]:
    row = conn.execute(
        "SELECT coalesce(sum(tokens_in), 0) AS i, coalesce(sum(tokens_out), 0) AS o,"
        " coalesce(sum(cost_usd), 0) AS c FROM extraction"
        " WHERE run_kind = 'eval' AND job_run_id = %s",
        (run_id,),
    ).fetchone()
    conn.commit()
    if row is None:
        return 0, 0, Decimal(0)
    return int(row["i"]), int(row["o"]), Decimal(row["c"])


def _write_reports(report: GoldenReport, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{report.run_at:%Y%m%dT%H%M%SZ}-{report.prompt_version}"
    markdown = out_dir / f"{stem}.md"
    markdown.write_text(render_markdown(report), encoding="utf-8")
    (out_dir / f"{stem}.json").write_text(render_json(report), encoding="utf-8")
    return markdown


def _identifier(value: str, label: str) -> sql.Identifier:
    return sql.Identifier(check_identifier(value, label))


def log_table_exists(database_url: str, log_schema: str) -> bool:
    with _admin(database_url) as admin:
        row = admin.execute(
            "SELECT to_regclass(%s) IS NOT NULL AS found",
            (f"{check_identifier(log_schema, 'log_schema')}.golden_run",),
        ).fetchone()
    return bool(row and row["found"])


def write_golden_run(
    conn: Conn,
    log_schema: str,
    run_schema: str,
    job_run_id: int,
    *,
    run_name: str,
    mode: Literal["live", "replay"],
    max_usd: Decimal,
    stopped_by_cap: bool,
) -> int:
    """One summary row of the run's eval extraction rows, in the log schema. Commits."""
    statement = sql.SQL(
        "INSERT INTO {log}.golden_run (run_name, mode, model, prompt_version, calls, tokens_in,"
        " tokens_out, cost_usd, max_usd, stopped_by_cap)"
        " SELECT %s, %s, %s, %s, count(*), coalesce(sum(tokens_in), 0),"
        " coalesce(sum(tokens_out), 0), coalesce(sum(cost_usd), 0), %s, %s"
        " FROM {run}.extraction WHERE run_kind = 'eval' AND job_run_id = %s RETURNING id"
    ).format(log=_identifier(log_schema, "log_schema"), run=_identifier(run_schema, "run_schema"))
    row = conn.execute(
        statement,
        (run_name, mode, EXTRACT_MODEL, PROMPT_VERSION, max_usd, stopped_by_cap, job_run_id),
    ).fetchone()
    conn.commit()
    if row is None:
        raise RuntimeError("golden_run insert returned no row")
    return int(row["id"])


def run_golden(
    database_url: str,
    golden_path: Path,
    fixtures_dir: Path,
    *,
    live: bool,
    replay_dir: Path | None,
    max_usd: Decimal,
    out_dir: Path,
    prices: Mapping[str, ModelPrice] | None = None,
    log_schema: str = "public",
    keep: bool = False,
    api: MessagesAPI | None = None,
) -> GoldenReport:
    """One scored run. A refused input raises GoldenRefused before the throwaway schema exists;
    a failed golden_run write raises it after, with the schema kept and the run's own error, if
    any, as its cause.

    prices None means PRICES when live and ZERO_PRICES in replay. api None means the SDK in
    live mode. The cap is max_usd, held per run, apart from the daily production cap. Reports
    go to out_dir/results and live outcomes to out_dir/saved/<run time>; out_dir must be
    outside the repository, since both hold article ids and saved outcomes hold quotes.
    """
    try:
        check_max_usd(max_usd)
    except MaxUsdRefused as exc:
        raise GoldenRefused(str(exc), 2) from None
    require_outside_repo(out_dir)
    require_loopback(database_url)
    if live == (replay_dir is not None):
        raise GoldenRefused("give exactly one of --live and --replay", 2)
    golden = load_golden(golden_path)
    missing = [a.id for a in golden.articles if not _fixture(fixtures_dir, a).is_file()]
    if live and missing:
        raise GoldenRefused(f"fixtures missing: {', '.join(missing)}", 2)
    table = prices if prices is not None else (PRICES if live else ZERO_PRICES)
    cap_usd = max_usd
    log.info("max_usd=%s cap_usd=%s", max_usd, cap_usd)
    docs = [
        _estimate_doc(a, _page(_fixture(fixtures_dir, a)))
        for a in golden.articles
        if a.id not in missing
    ]
    estimate = pre_run_estimate(docs, table)
    log.info("pessimistic estimate for %d calls: %s USD", len(docs), estimate)
    if estimate > cap_usd:
        raise GoldenRefused(f"estimate {estimate} USD is over cap_usd {cap_usd} USD", 1)
    if not log_table_exists(database_url, log_schema):
        raise GoldenRefused(
            f"{log_schema}.golden_run is missing: migrate the local database to head", 1
        )
    run_at = datetime.now(UTC)
    mode: Literal["live", "replay"] = "live" if live else "replay"
    run_name = f"{run_at:%Y%m%dT%H%M%SZ}-{mode}-{secrets.token_hex(4)}"
    replay = ReplayAPI(replay_dir) if replay_dir is not None else None
    sdk: MessagesAPI
    if replay is not None:
        sdk = replay
    else:
        sdk = api or anthropic_api(anthropic_api_key(), EXTRACT_TIMEOUT_S)
    save_dir = out_dir / SAVED_NAME / f"{run_at:%Y%m%dT%H%M%SZ}" if live else None
    schema = f"rw_golden_{secrets.token_hex(4)}"
    with _admin(database_url) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    run_id: int | None = None
    stopped = False
    body_error: BaseException | None = None
    try:
        upgrade(database_url, app_role=GOLDEN_APP_ROLE, schema=schema)
        conn = _open(database_url, schema)
        try:
            load_sources(conn, SOURCES_CSV)
            seed_refineries(conn, refineries_csv_path())
            conn.commit()
            store = MemoryStore()
            stored = _store_articles(conn, store, golden, fixtures_dir)
            run_id = start_run(conn, GOLDEN_JOB, interval_min=0)
            if run_id is None:
                raise RuntimeError("a golden run is already going in this schema")
            client = GoldenClient(
                sdk,
                cap_usd=cap_usd,
                eval_run_id=run_id,
                prices=table,
                save_dir=save_dir,
            )
            statuses: dict[str, ArticleStatus] = {}
            extracted = _extract_all(conn, client, replay, store, stored, statuses, run_id)
            stopped = extracted.stopped_by_cap
            tokens_in, tokens_out, cost = _spend(conn, run_id)
        finally:
            conn.close()
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        try:
            _log_and_drop(
                database_url,
                log_schema,
                schema,
                run_id,
                run_name=run_name,
                mode=mode,
                max_usd=max_usd,
                stopped_by_cap=stopped,
                keep=keep,
            )
        except GoldenRefused as refused:
            # Keep the run's own failure visible as the cause, not hidden behind this one.
            if body_error is not None:
                raise refused from body_error
            raise
    report = score(
        golden,
        extracted.predicted,
        facts=RunFacts(
            run_at=run_at,
            statuses=statuses,
            label_conflicts=KNOWN_LABEL_CONFLICTS,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost,
            max_usd=max_usd,
            cap_usd=cap_usd,
        ),
    )
    _write_reports(report, out_dir / RESULTS_NAME)
    return report


def require_outside_repo(out_dir: Path) -> None:
    resolved = out_dir.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise GoldenRefused("GOLDEN_OUT_DIR must be outside the repository", 2)


def default_out_dir(golden_path: Path) -> Path:
    """A runs folder beside the golden file, which lives outside the repository."""
    return golden_path.resolve().parent / DEFAULT_OUT_NAME


def _log_and_drop(
    database_url: str,
    log_schema: str,
    schema: str,
    run_id: int | None,
    *,
    run_name: str,
    mode: Literal["live", "replay"],
    max_usd: Decimal,
    stopped_by_cap: bool,
    keep: bool,
) -> None:
    """Writes the summary row, then drops the schema. A failed write keeps the schema."""
    try:
        if run_id is not None:
            with _open(database_url, schema) as conn:
                write_golden_run(
                    conn,
                    log_schema,
                    schema,
                    run_id,
                    run_name=run_name,
                    mode=mode,
                    max_usd=max_usd,
                    stopped_by_cap=stopped_by_cap,
                )
    except Exception as exc:
        message = f"golden_run not written ({type(exc).__name__}); kept {schema}"
        raise GoldenRefused(message, 1) from exc
    if not keep:
        with _admin(database_url) as admin:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _setting(name: str) -> str:
    return os.environ.get(name, "")


def main(argv: Sequence[str] | None = None) -> int:
    """python -m refinery_watch.extract.golden --live --yes | --replay DIR [--max-usd USD]"""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    parser = argparse.ArgumentParser(prog="python -m refinery_watch.extract.golden")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--max-usd")
    parser.add_argument("--keep", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    try:
        max_usd = parse_max_usd(args.max_usd)
    except MaxUsdRefused as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    if args.live == (args.replay is not None):
        sys.stderr.write("give exactly one of --live and --replay\n")
        return 2
    if args.live and not args.yes:
        sys.stderr.write("live mode spends money: add --yes\n")
        return 2
    golden_path = _setting("GOLDEN_PATH")
    fixtures_dir = _setting("GOLDEN_FIXTURES_DIR")
    if not golden_path or not fixtures_dir:
        sys.stderr.write("GOLDEN_PATH and GOLDEN_FIXTURES_DIR must be set\n")
        return 2
    url = _setting("GOLDEN_DATABASE_URL")
    if not url:
        sys.stderr.write(
            "GOLDEN_DATABASE_URL is not set: give the owner role URL of a loopback test database\n"
        )
        return 2
    out_setting = _setting("GOLDEN_OUT_DIR")
    out_dir = Path(out_setting) if out_setting else default_out_dir(Path(golden_path))
    try:
        require_loopback(url)
        report = run_golden(
            url,
            Path(golden_path),
            Path(fixtures_dir),
            live=args.live,
            replay_dir=args.replay,
            max_usd=max_usd,
            out_dir=out_dir,
            keep=args.keep,
        )
    except GoldenRefused as exc:
        sys.stderr.write(f"{exc}\n")
        return exc.exit_code
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
