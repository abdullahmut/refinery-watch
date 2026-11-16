import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from refinery_watch.extract import schema
from refinery_watch.extract.schema import (
    ExtractedEvent,
    ExtractionOutput,
    output_schema,
    parse_output,
)
from refinery_watch.llm.client import json_schema_for

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "extract" / "output_g001_shape.json"


def sample() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return data


def test_parse_output_accepts_the_invented_fixture() -> None:
    out = parse_output(FIXTURE.read_text(encoding="utf-8"))
    assert len(out.events) == 5
    assert len(out.non_events) == 1
    assert parse_output(sample()) == out


def _event_with(**over: Any) -> dict[str, Any]:
    data = sample()
    data["events"][0].update(over)
    return data


@pytest.mark.parametrize(
    "data",
    [
        _event_with(extra_field=1),
        _event_with(unit_code="XYZ"),
        _event_with(refinery_id="R12"),
        _event_with(evidence=""),
        _event_with(capacity_affected_kbd=0),
        {k: v for k, v in sample().items() if k != "needs_review"},
        {**sample(), "confidence": "high"},
    ],
)
def test_bad_output_raises(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        parse_output(data)


def test_none_raises() -> None:
    with pytest.raises(ValidationError):
        parse_output(None)


def _objects(node: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("type") == "object" or "properties" in node:
            found.append(node)
        for value in node.values():
            found.extend(_objects(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_objects(item))
    return found


@pytest.mark.parametrize("make", [ExtractionOutput.model_json_schema, output_schema])
def test_every_object_is_closed_and_fully_required(make: Any) -> None:
    objects = _objects(make())
    assert len(objects) == 3
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert obj["required"] == list(obj["properties"])


def test_output_schema_lists_every_event_field_and_serialises() -> None:
    sent = output_schema()
    defs = sent["$defs"]
    assert isinstance(defs, dict)
    assert list(defs["ExtractedEvent"]["properties"]) == list(ExtractedEvent.model_fields)
    assert json.loads(json.dumps(sent)) == sent
    assert sent["type"] == "object"


def test_output_schema_drops_keywords_the_api_rejects() -> None:
    text = json.dumps(output_schema())
    for keyword in ('"pattern"', '"maxLength"', '"minLength"', '"exclusiveMinimum"'):
        assert keyword not in text


def test_the_client_sends_the_same_schema() -> None:
    assert json_schema_for(ExtractionOutput) == output_schema()


def test_confidence_is_not_a_field() -> None:
    assert "confidence" not in ExtractedEvent.model_fields


def test_extract_package_init_stays_empty() -> None:
    init = Path(schema.__file__).with_name("__init__.py")
    assert init.read_text(encoding="utf-8").strip() == ""


@pytest.mark.parametrize("name", ["non_events", "unmatched", "needs_review"])
def test_note_lists_over_twenty_entries_are_invalid(name: str) -> None:
    data = sample()
    entry: object = {"what": "w", "why": "y"} if name == "non_events" else "a plant"
    data[name] = [entry] * 21
    with pytest.raises(ValidationError):
        parse_output(data)
    data[name] = [entry] * 20
    parse_output(data)


@pytest.mark.parametrize("field_name", ["what", "why"])
def test_non_event_text_over_200_characters_is_invalid(field_name: str) -> None:
    data = sample()
    data["non_events"][0][field_name] = "x" * 201
    with pytest.raises(ValidationError):
        parse_output(data)
