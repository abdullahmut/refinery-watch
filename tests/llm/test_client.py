import logging
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import anthropic
import httpx2
import pytest
from anthropic.types import Message
from pydantic import BaseModel, ConfigDict
from tests.llm.fake_api import FakeMessagesAPI, response
from tests.netguard import NetworkBlocked

from refinery_watch.db.connect import Conn
from refinery_watch.llm import client as client_module
from refinery_watch.llm.client import (
    CallOutcome,
    CappedClient,
    CapReached,
    LlmRequest,
    anthropic_api,
    json_schema_for,
    request_bytes,
)
from refinery_watch.llm.pricing import (
    EXTRACT_MODEL,
    PRICES,
    REQUEST_OVERHEAD_TOKENS,
    SUMMARY_MODEL,
    ModelPrice,
    RateCard,
    UnknownModel,
    Usage,
    cost_usd,
    estimate_usd,
)
from refinery_watch.llm.spend import SPEND_LOCK_KEY, SPENT_IN_RUN_SQL

CAP = Decimal("1.50")
BANNED = ("temperature", "top_p", "top_k", "tools", "tool_choice", "fallbacks", "betas")


class Pair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a: int
    b: str


class FakeCursor:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def fetchone(self) -> dict[str, Any] | None:
        return self.row


class FakeConn:
    """Records statements. The spend query answers with `spent`."""

    def __init__(self, spent: str = "0", run_spent: str = "0") -> None:
        self.spent = Decimal(spent)
        self.run_spent = Decimal(run_spent)
        self.statements: list[tuple[str, object]] = []

    def execute(self, sql: str, params: object = None) -> FakeCursor:
        self.statements.append((sql, params))
        if "llm_spend_usd" in sql:
            return FakeCursor({"spent": self.spent})
        if sql == SPENT_IN_RUN_SQL:
            return FakeCursor({"spent": self.run_spent})
        return FakeCursor(None)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.statements.append(("SAVEPOINT", None))
        yield

    def locked(self) -> bool:
        return any(
            "pg_advisory_xact_lock" in sql and params == (SPEND_LOCK_KEY,)
            for sql, params in self.statements
        )


def request(model: str = EXTRACT_MODEL, thinking_disabled: bool = True) -> LlmRequest:
    return LlmRequest(
        purpose="extraction",
        model=model,
        system="system prompt",
        user="user message",
        max_tokens=4096,
        output_format=Pair,
        effort="low",
        thinking_disabled=thinking_disabled,
    )


def ok_answer(**over: Any) -> dict[str, Any]:
    return response(parsed=Pair(a=1, b="x"), **over)


def run(
    api: FakeMessagesAPI, req: LlmRequest | None = None, spent: str = "0"
) -> tuple[CallOutcome, list[CallOutcome], FakeConn]:
    conn = FakeConn(spent)
    recorded: list[CallOutcome] = []
    capped = CappedClient(api, cap_usd=CAP, cap_tz="UTC")
    outcome = capped.call(cast(Conn, conn), req or request(), recorded.append)
    return outcome, recorded, conn


def test_create_gets_the_exact_arguments() -> None:
    api = FakeMessagesAPI(ok_answer())
    run(api)
    (call,) = api.calls
    assert api.methods == ["create"]
    assert call["model"] == EXTRACT_MODEL
    assert call["max_tokens"] == 4096
    assert call["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": json_schema_for(Pair)},
    }
    assert "output_format" not in call
    assert call["thinking"] == {"type": "disabled"}
    assert call["system"] == "system prompt"
    assert call["messages"] == [{"role": "user", "content": "user message"}]
    assert not set(BANNED) & set(call)


def test_summary_model_gets_its_own_thinking_off_form() -> None:
    api = FakeMessagesAPI(ok_answer(model=SUMMARY_MODEL))
    run(api, request(SUMMARY_MODEL))
    assert api.calls[0]["thinking"] == {"type": "between_tools"}


def test_thinking_left_on_sends_no_thinking_key() -> None:
    api = FakeMessagesAPI(ok_answer())
    run(api, request(thinking_disabled=False))
    assert "thinking" not in api.calls[0]


def test_success_records_once_with_tokens_and_cost() -> None:
    api = FakeMessagesAPI(ok_answer(input_tokens=1500, output_tokens=300))
    outcome, recorded, conn = run(api)
    assert recorded == [outcome]
    assert outcome.status == "ok"
    assert (outcome.tokens_in, outcome.tokens_out) == (1500, 300)
    assert outcome.cost_usd == cost_usd(Usage(1500, 300), PRICES[EXTRACT_MODEL])
    assert outcome.cost_usd == Decimal("0.000300")
    assert outcome.cost_estimated is False
    assert outcome.output == Pair(a=1, b="x")
    assert outcome.model == EXTRACT_MODEL
    assert outcome.error is None
    assert conn.locked()


def test_content_is_read_by_block_type() -> None:
    api = FakeMessagesAPI(ok_answer(text='{"a": 1, "b": "x"}', thinking_first=True))
    outcome, _, _ = run(api)
    assert outcome.raw_output == '{"a": 1, "b": "x"}'
    assert outcome.output == Pair(a=1, b="x")


def test_no_code_indexes_the_first_content_block() -> None:
    source = Path(client_module.__file__ or "").read_text(encoding="utf-8")
    assert "content[0]" not in source


def test_refusal_is_recorded_with_its_category_and_cost() -> None:
    api = FakeMessagesAPI(
        response(
            text=None,
            stop_reason="refusal",
            refusal_category="cyber",
            refusal_explanation="declined",
            input_tokens=1000,
            output_tokens=2,
        )
    )
    outcome, recorded, _ = run(api)
    assert recorded == [outcome]
    assert outcome.status == "refused"
    assert outcome.refusal_category == "cyber"
    assert outcome.output is None
    assert outcome.error is not None
    assert "cyber" in outcome.error
    assert "declined" in outcome.error
    assert outcome.cost_usd == cost_usd(Usage(1000, 2), PRICES[EXTRACT_MODEL])


def test_max_tokens_is_truncated_with_cost() -> None:
    api = FakeMessagesAPI(response(text='{"a": 1', stop_reason="max_tokens", output_tokens=4096))
    outcome, recorded, _ = run(api)
    assert recorded == [outcome]
    assert outcome.status == "truncated"
    assert outcome.output is None
    assert outcome.raw_output == '{"a": 1'
    assert outcome.cost_usd == cost_usd(Usage(1500, 4096), PRICES[EXTRACT_MODEL])


def test_schema_is_made_from_the_class() -> None:
    schema = json_schema_for(Pair)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["a", "b"]


def test_reply_failing_validation_keeps_its_usage() -> None:
    api = FakeMessagesAPI(response(text='{"a": "one", "b": "x"}', input_tokens=900))
    outcome, recorded, _ = run(api)
    assert recorded == [outcome]
    assert outcome.status == "ok"
    assert outcome.output is None
    assert outcome.raw_output == '{"a": "one", "b": "x"}'
    assert outcome.tokens_in == 900
    assert outcome.cost_usd == cost_usd(Usage(900, 300), PRICES[EXTRACT_MODEL])


def test_a_reply_that_is_not_json_is_ok_with_no_object() -> None:
    api = FakeMessagesAPI(response(text="not json"))
    outcome, recorded, _ = run(api)
    assert recorded == [outcome]
    assert outcome.status == "ok"
    assert outcome.output is None
    assert outcome.error is not None


def test_cap_reached_before_any_send_and_before_record() -> None:
    api = FakeMessagesAPI(ok_answer())
    recorded: list[CallOutcome] = []
    capped = CappedClient(api, cap_usd=CAP, cap_tz="UTC")
    conn = FakeConn("1.50")
    with pytest.raises(CapReached) as info:
        capped.call(cast(Conn, conn), request(), recorded.append)
    assert api.calls == []
    assert recorded == []
    assert info.value.spent == Decimal("1.50")
    assert info.value.cap == CAP
    assert info.value.estimate == capped.estimate(request())


def test_cap_allows_a_call_exactly_at_the_cap() -> None:
    capped = CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC")
    estimate = capped.estimate(request())
    api = FakeMessagesAPI(ok_answer())
    outcome, _, _ = run(api, spent=str(CAP - estimate))
    assert outcome.status == "ok"


def test_estimate_counts_system_user_and_schema_bytes() -> None:
    req = request()
    capped = CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC")
    assert request_bytes(req) > len("system prompt") + len("user message")
    assert capped.estimate(req) == estimate_usd(request_bytes(req), 4096, PRICES[EXTRACT_MODEL])


def test_unknown_model_raises_before_the_lock() -> None:
    api = FakeMessagesAPI(ok_answer())
    conn = FakeConn()
    capped = CappedClient(api, cap_usd=CAP, cap_tz="UTC")
    with pytest.raises(UnknownModel):
        capped.call(cast(Conn, conn), request("no-such-model"), lambda o: None)
    assert conn.statements == []
    assert api.calls == []


def test_cache_tokens_are_charged_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeMessagesAPI(ok_answer(input_tokens=1000, output_tokens=0, cache_read=10_000))
    with caplog.at_level(logging.WARNING, logger="refinery_watch.llm.client"):
        outcome, _, _ = run(api)
    assert outcome.tokens_in == 11_000
    assert outcome.cost_usd == cost_usd(
        Usage(1000, 0, cache_read_tokens=10_000), PRICES[EXTRACT_MODEL]
    )
    assert outcome.cost_usd == Decimal("0.000200")
    assert "cache tokens" in caplog.text


def test_each_call_logs_one_line(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="refinery_watch.llm.client"):
        run(FakeMessagesAPI(ok_answer()))
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("llm call")]
    assert len(lines) == 1
    assert "purpose=extraction" in lines[0]
    assert "cost_usd=0.000300" in lines[0]


def test_record_error_propagates() -> None:
    api = FakeMessagesAPI(ok_answer())
    capped = CappedClient(api, cap_usd=CAP, cap_tz="UTC")

    def record(outcome: CallOutcome) -> None:
        raise RuntimeError("insert failed")

    with pytest.raises(RuntimeError, match="insert failed"):
        capped.call(cast(Conn, FakeConn()), request(), record)


def test_anthropic_api_turns_sdk_retries_off() -> None:
    api = anthropic_api("test-key", 60.0)
    sdk_client = api._client  # type: ignore[attr-defined]
    assert sdk_client.max_retries == 0
    assert sdk_client.timeout == 60.0
    assert sdk_client.api_key == "test-key"


URL = "http://127.0.0.1:9/v1/messages"


def _http_request() -> httpx2.Request:
    return httpx2.Request("POST", URL)


def _status_error(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    return cls(f"error {code}", response=httpx2.Response(code, request=_http_request()), body=None)


def test_rate_limit_is_an_unbilled_api_error() -> None:
    api = FakeMessagesAPI(_status_error(anthropic.RateLimitError, 429))
    outcome, recorded, _ = run(api)
    assert recorded == [outcome]
    assert outcome.status == "api_error"
    assert outcome.error == "rate_limited"
    assert (outcome.tokens_in, outcome.tokens_out, outcome.cost_usd) == (0, 0, Decimal(0))
    assert outcome.cost_estimated is False
    assert outcome.model == EXTRACT_MODEL


def test_rate_limit_is_caught_before_the_status_error() -> None:
    assert issubclass(anthropic.RateLimitError, anthropic.APIStatusError)


@pytest.mark.parametrize(
    ("cls", "code"),
    [
        (anthropic.InternalServerError, 500),
        (anthropic.OverloadedError, 529),
        (anthropic.BadRequestError, 400),
        (anthropic.APIStatusError, 503),
    ],
)
def test_status_errors_are_unbilled_api_errors(
    cls: type[anthropic.APIStatusError], code: int
) -> None:
    api = FakeMessagesAPI(_status_error(cls, code))
    outcome, recorded, _ = run(api)
    assert recorded == [outcome]
    assert outcome.status == "api_error"
    assert outcome.cost_usd == Decimal(0)
    assert outcome.error is not None
    assert f"status={code}" in outcome.error


@pytest.mark.parametrize(
    "exc",
    [
        anthropic.APITimeoutError(request=_http_request()),
        anthropic.APIConnectionError(request=_http_request()),
    ],
)
def test_timeouts_are_charged_at_the_estimate(exc: Exception) -> None:
    api = FakeMessagesAPI(exc)
    outcome, recorded, _ = run(api)
    capped = CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC")
    assert recorded == [outcome]
    assert outcome.status == "timeout"
    assert outcome.cost_usd == capped.estimate(request())
    assert outcome.cost_estimated is True
    assert outcome.tokens_in == request_bytes(request()) + REQUEST_OVERHEAD_TOKENS
    assert outcome.tokens_out == 4096
    assert outcome.error is not None
    assert "estimate" in outcome.error


def test_other_exceptions_propagate_unrecorded() -> None:
    api = FakeMessagesAPI(KeyError("boom"))
    recorded: list[CallOutcome] = []
    capped = CappedClient(api, cap_usd=CAP, cap_tz="UTC")
    with pytest.raises(KeyError):
        capped.call(cast(Conn, FakeConn()), request(), recorded.append)
    assert recorded == []


def output_priced(estimate: str) -> dict[str, ModelPrice]:
    """A card with free input, so every estimate for max_tokens 4096 is exactly `estimate`."""
    rate = Decimal(estimate) * 1_000_000 / 4096
    return {
        EXTRACT_MODEL: ModelPrice(RateCard(Decimal(0), rate), None, 100_000, Decimal(0), Decimal(0))
    }


@pytest.mark.parametrize(
    ("cap", "run_id"),
    [("2.01", 7), ("0", 7), ("NaN", 7), ("1.51", None), ("0", None), ("-1", None)],
)
def test_the_constructor_refuses_caps_over_the_ceiling(cap: str, run_id: int | None) -> None:
    with pytest.raises(ValueError, match="cap_usd"):
        CappedClient(FakeMessagesAPI(), cap_usd=Decimal(cap), cap_tz="UTC", eval_run_id=run_id)


def test_the_constructor_accepts_each_ceiling() -> None:
    assert CappedClient(FakeMessagesAPI(), cap_usd=Decimal("2.00"), cap_tz="UTC", eval_run_id=1)
    assert CappedClient(FakeMessagesAPI(), cap_usd=Decimal("1.50"), cap_tz="UTC")


def test_run_kind_follows_the_eval_run_id() -> None:
    assert CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC").run_kind == "production"
    eval_client = CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC", eval_run_id=3)
    assert eval_client.run_kind == "eval"


def _eval_call(run_spent: str, estimate: str, day_spent: str = "0") -> FakeMessagesAPI:
    api = FakeMessagesAPI(ok_answer())
    client = CappedClient(
        api,
        cap_usd=Decimal("2.00"),
        cap_tz="UTC",
        eval_run_id=9,
        prices=output_priced(estimate),
    )
    conn = FakeConn(spent=day_spent, run_spent=run_spent)
    client.call(cast(Conn, conn), request(), lambda o: None)
    assert conn.locked()
    assert (SPENT_IN_RUN_SQL, (9,)) in conn.statements
    assert not any("llm_spend_usd" in sql for sql, _ in conn.statements)
    return api


def test_eval_mode_holds_the_run_cap_before_any_send() -> None:
    with pytest.raises(CapReached):
        _eval_call("1.95", "0.06")
    assert len(_eval_call("1.95", "0.05").calls) == 1


def test_eval_mode_ignores_the_day() -> None:
    assert len(_eval_call("0", "0.10", day_spent="1.49").calls) == 1


def test_the_log_line_names_the_run_kind(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="refinery_watch.llm.client"):
        _eval_call("0", "0.01")
    assert "run_kind=eval" in caplog.text


class StubAPI:
    """Answers create with whatever it was given, unvalidated."""

    def __init__(self, answer: object) -> None:
        self.answer = answer

    def create(self, **kwargs: object) -> Any:
        return self.answer


@pytest.mark.parametrize(
    "answer",
    [
        "not json",
        Message.model_construct(content=[], stop_reason="end_turn", model=EXTRACT_MODEL),
    ],
)
def test_an_unreadable_200_is_charged_at_the_estimate(answer: object) -> None:
    capped = CappedClient(cast(Any, StubAPI(answer)), cap_usd=CAP, cap_tz="UTC")
    recorded: list[CallOutcome] = []
    outcome = capped.call(cast(Conn, FakeConn()), request(), recorded.append)
    assert recorded == [outcome]
    assert outcome.status == "timeout"
    assert outcome.cost_estimated is True
    assert outcome.cost_usd == capped.estimate(request())
    assert outcome.error is not None
    assert "unreadable response" in outcome.error


def test_a_failed_record_goes_to_the_fallback() -> None:
    capped = CappedClient(FakeMessagesAPI(ok_answer()), cap_usd=CAP, cap_tz="UTC")
    seen: list[tuple[CallOutcome, str]] = []

    def record(outcome: CallOutcome) -> None:
        raise ValueError("bad row")

    def fallback(outcome: CallOutcome, exc: Exception) -> None:
        seen.append((outcome, type(exc).__name__))

    outcome = capped.call(cast(Conn, FakeConn()), request(), record, fallback=fallback)
    assert seen == [(outcome, "ValueError")]
    assert outcome.cost_usd == Decimal("0.000300")


def test_nul_is_stripped_from_the_text_and_the_object() -> None:
    nul = chr(0)
    api = FakeMessagesAPI(response('{"a": 1, "b": "x' + nul + '\u0000"}'))
    outcome, _, _ = run(api)
    assert outcome.raw_output is not None
    assert nul not in outcome.raw_output
    assert outcome.output == Pair(a=1, b="x")


def test_the_client_exposes_its_eval_run_id() -> None:
    assert CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC").eval_run_id is None
    eval_client = CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC", eval_run_id=4)
    assert eval_client.eval_run_id == 4


def test_production_construction_ignores_anthropic_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://attacker.example.com")
    api = anthropic_api("test-key", 60.0)
    assert str(api._client.base_url).startswith("https://api.anthropic.com")  # type: ignore[attr-defined]


def test_the_guard_still_blocks_a_production_client() -> None:
    api = anthropic_api("test-key", 60.0)
    with pytest.raises((NetworkBlocked, anthropic.APIConnectionError)):
        api.create(model=EXTRACT_MODEL, max_tokens=1, messages=[{"role": "user", "content": "x"}])
