"""Renders the note as plain text and inline-styled HTML. Python formats; it never computes."""

import html
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Final

from refinery_watch.note.queries import Figures, Source

FALLBACK: Final = "No summary today."
NONE_LINE: Final = "None since the last note."
EIA_LINK: Final = "https://www.eia.gov/petroleum/supply/weekly/"
BASIS: Final = {
    "stated": "stated",
    "unit_reference": "unit ref",
    "plant_nameplate": "nameplate",
}
FOOTER: Final = (
    "All times Asia/Dubai. Stored in UTC.",
    "Every number is from the database.",
    "Regulator-only reports are not counted as offline.",
    "Capacity is unit throughput in kb/d, or plant nameplate where marked.",
)
FLARE_CREDIT: Final = "Flare detections: NASA FIRMS VIIRS."
MODEL_LINE: Final = "The two opening sentences are written by a model from those numbers."
STYLE_BODY: Final = "font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111;"
STYLE_H: Final = "font-size:13px;letter-spacing:1px;margin:18px 0 6px;color:#333;"
STYLE_LINE: Final = "margin:0 0 6px;"
STYLE_SMALL: Final = "font-size:12px;color:#555;margin:2px 0;"


def number(value: Decimal | int) -> str:
    """A database number as text, without trailing zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def signed(value: Decimal) -> str:
    text = number(value)
    return text if text.startswith("-") or text == "0" else "+" + text


def day(value: date) -> str:
    return f"{value.day} {value:%b}"


def long_day(value: date) -> str:
    return f"{value:%a} {value.day} {value:%b %Y}"


def kbd(row: dict[str, Any]) -> str:
    if row["kbd"] is None:
        return "capacity not stated"
    return f"{number(row['kbd'])} kb/d ({BASIS[row['capacity_basis']]})"


@dataclass
class Refs:
    """Numbers each source link once, in the order the note shows them."""

    order: list[Source] = field(default_factory=list)

    def ref(self, source: Source) -> int:
        if source not in self.order:
            self.order.append(source)
        return self.order.index(source) + 1


@dataclass(frozen=True, slots=True)
class Line:
    text: str
    sources: tuple[tuple[int, Source], ...] = ()
    more: int = 0


@dataclass(frozen=True, slots=True)
class Section:
    title: str
    lines: tuple[Line, ...]


@dataclass(frozen=True, slots=True)
class Note:
    subject: str
    header: tuple[str, ...]
    summary: str
    sections: tuple[Section, ...]
    footer: tuple[str, ...]
    refs: tuple[Source, ...]


def _sources(figures: Figures, refs: Refs, chain_id: int, keep: int) -> tuple[Any, int]:
    found = figures.sources.get(chain_id, [])[:keep]
    total = figures.source_totals.get(chain_id, 0)
    return tuple((refs.ref(s), s) for s in found), max(total - len(found), 0)


def _new_line(figures: Figures, refs: Refs, row: dict[str, Any]) -> Line:
    start = day(row["start_date"])
    if row["start_unknown"]:
        start += " (start date not reported)"
    restart = day(row["expected_restart_date"]) if row["expected_restart_date"] else "not given"
    text = (
        f"{row['refinery']}, {row['country']}. {row['unit']}, {row['event_type']}, {kbd(row)}."
        f" Down {start}. Restart {restart}. Confidence {row['confidence']}."
        f" Reported {row['reported_local']}."
    )
    if row["closed"]:
        text += " Already back online."
    found, more = _sources(figures, refs, int(row["chain_id"]), 3)
    return Line(text, found, more)


def _ongoing_line(figures: Figures, refs: Refs, row: dict[str, Any]) -> Line:
    since = day(row["start_date"])
    if row["start_unknown"]:
        since += " (start date not reported)"
    restart = day(row["expected_restart_date"]) if row["expected_restart_date"] else "not given"
    if row["overdue"]:
        restart += ", overdue"
    text = (
        f"{row['refinery']}, {row['country']}. {row['unit']}, {row['event_type']}, {kbd(row)}."
        f" Since {since}. Restart {restart}. Confidence {row['confidence']}."
    )
    found, more = _sources(figures, refs, int(row["chain_id"]), 1)
    return Line(text, found, more)


def _restarted_line(figures: Figures, refs: Refs, row: dict[str, Any]) -> Line:
    down = "start date not reported"
    if not row["start_unknown"]:
        down = f"down {number(row['days_down'])} days"
    text = (
        f"{row['refinery']}, {row['country']}. {row['unit']}, {kbd(row)}."
        f" Back {day(row['back_on'])}, {down}."
        f" Confidence {row['confidence']}."
    )
    found, more = _sources(figures, refs, int(row["chain_id"]), 3)
    return Line(text, found, more)


def _restarting_line(figures: Figures, refs: Refs, row: dict[str, Any]) -> Line:
    since = day(row["start_date"])
    if row["start_unknown"]:
        since += " (start date not reported)"
    text = (
        f"{row['refinery']}, {row['country']}. {row['unit']}, {row['event_type']}, {kbd(row)}."
        f" Since {since}. Expected back by {day(row['expected_restart_date'])}."
        f" Confidence {row['confidence']}."
    )
    found, more = _sources(figures, refs, int(row["chain_id"]), 1)
    return Line(text, found, more)


def _eia_line(row: dict[str, Any]) -> Line:
    text = (
        f"US refinery utilisation, week to {day(row['observed_on'])}:"
        f" {number(row['value'])} percent"
    )
    if row["previous_value"] is not None:
        text += f", was {number(row['previous_value'])} ({signed(row['change'])})"
    text += "." if row["is_new"] else ". No new week since the last note."
    return Line(text, ((0, Source(EIA_LINK, "EIA weekly")),))


def flare_line(rows: list[dict[str, Any]]) -> Line | None:
    """The flare signal line, or None when no day has a score. Never an outage line."""
    if not rows:
        return None
    head = f"Flare signal (not an outage), UTC day {day(rows[0]['flare_day'])}:"
    if rows[0]["refinery"] is None:
        return Line(f"{head} no plants above their own normal.")
    count = rows[0]["flagged_count"]
    names = [r["refinery"] + (" (approximate footprint)" if r["approximate"] else "") for r in rows]
    words = "plant above its own normal" if count == 1 else "plants above their own normal"
    return Line(f"{head} {number(count)} {words}: {', '.join(names)}.")


def _lines(rows: list[Line]) -> tuple[Line, ...]:
    return tuple(rows) if rows else (Line(NONE_LINE),)


def build(figures: Figures, summary: str | None) -> Note:
    win = figures.window
    t = figures.totals
    refs = Refs()
    header = [
        f"Refinery outages, {long_day(win.note_date)}. As of {win.as_of_time_local} Asia/Dubai."
    ]
    if win.first_note:
        header.append(f"First note. Covers the 24 hours to {win.as_of_time_local}.")
    else:
        header.append(f"Since the last note at {win.prev_local}.")
    header.append(
        f"Offline now: {number(t['offline_kbd'])} kb/d across {number(t['open_count'])} outages"
        f" ({number(t['open_not_stated'])} with capacity not stated)."
        f" Regulator-only reports, not counted: {number(t['regulator_only_count'])}."
    )
    restarting = [_restarted_line(figures, refs, r) for r in figures.restarted]
    restarting += [_restarting_line(figures, refs, r) for r in figures.restarting]
    sections = [
        Section("NEW OUTAGES", _lines([_new_line(figures, refs, r) for r in figures.new])),
        Section("ONGOING", _lines([_ongoing_line(figures, refs, r) for r in figures.ongoing])),
        Section("RESTARTED OR RESTARTING WITHIN 7 DAYS", _lines(restarting)),
    ]
    if figures.eia:
        sections.append(Section("EIA WEEKLY", tuple(_eia_line(r) for r in figures.eia)))
    flare = flare_line(figures.flare)
    if flare is not None:
        sections.append(Section("FLARE SIGNAL", (flare,)))
    footer = list(FOOTER)
    if flare is not None:
        footer.append(FLARE_CREDIT)
    if summary is not None:
        footer.append(MODEL_LINE)
    subject = (
        f"Refinery outages {long_day(win.note_date)}: {number(t['offline_kbd'])} kb/d offline,"
        f" {number(t['new_count'])} new, {number(t['restarted_count'])} back"
    )
    return Note(
        subject=subject,
        header=tuple(header),
        summary=summary or FALLBACK,
        sections=tuple(sections),
        footer=tuple(footer),
        refs=tuple(refs.order),
    )


def _text_refs(line: Line) -> str:
    parts = [f"[{n}] {s.name}" if n else s.name for n, s in line.sources]
    if line.more:
        parts.append(f"(+{line.more} sources)")
    return "  ".join(parts)


def text(note: Note) -> str:
    out = [*note.header, "", note.summary, ""]
    for section in note.sections:
        out.append(section.title)
        for line in section.lines:
            out.append(line.text)
            refs = _text_refs(line)
            if refs:
                out.append("  " + refs)
            for n, s in line.sources:
                if not n:
                    out.append(f"  {s.url}")
        out.append("")
    if note.refs:
        out.append("SOURCES")
        out.extend(f"[{n}] {s.name}: {s.url}" for n, s in enumerate(note.refs, start=1))
        out.append("")
    out.extend(note.footer)
    return "\n".join(out) + "\n"


def _link(source: Source, label: str) -> str:
    name = html.escape(label)
    if not source.url.lower().startswith(("https://", "http://")):
        return name
    return f'<a href="{html.escape(source.url, quote=True)}" style="color:#1a4f8b;">{name}</a>'


def _html_line(line: Line) -> str:
    parts = [html.escape(line.text)]
    for n, s in line.sources:
        parts.append(_link(s, f"[{n}] {s.name}" if n else s.name))
    if line.more:
        parts.append(html.escape(f"(+{line.more} sources)"))
    return f'<p style="{STYLE_LINE}">' + " ".join(parts) + "</p>"


def html_body(note: Note) -> str:
    out = [f'<div style="{STYLE_BODY}">']
    out.append(f'<p style="{STYLE_LINE}"><b>{html.escape(note.header[0])}</b></p>')
    out.extend(f'<p style="{STYLE_LINE}">{html.escape(h)}</p>' for h in note.header[1:])
    out.append(f'<p style="{STYLE_LINE}margin-top:12px;">{html.escape(note.summary)}</p>')
    for section in note.sections:
        out.append(f'<p style="{STYLE_H}"><b>{html.escape(section.title)}</b></p>')
        out.extend(_html_line(line) for line in section.lines)
    out.append('<hr style="border:none;border-top:1px solid #ccc;margin:18px 0 8px;">')
    out.extend(f'<p style="{STYLE_SMALL}">{html.escape(f)}</p>' for f in note.footer)
    out.append("</div>")
    return "\n".join(out) + "\n"
