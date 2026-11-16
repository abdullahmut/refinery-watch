"""The one way to call the model API: cap check first, cost recorded in the same transaction."""

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal, Protocol, cast

import anthropic
from anthropic.types import Message
from pydantic import BaseModel, ValidationError

from refinery_watch.db.connect import Conn
from refinery_watch.llm.pricing import (
    EXTRACT_TIMEOUT_S,
    GOLDEN_HARD_CAP_USD,
    HARD_CAP_USD,
    PRICES,
    REQUEST_OVERHEAD_TOKENS,
    ModelPrice,
    Usage,
    cost_usd,
    estimate_usd,
    price_for,
    thinking_off,
)
from refinery_watch.llm.spend import cap_allows, lock_spend, spent_in_run_usd, spent_today_usd

log = logging.getLogger(__name__)

NUL: Final = chr(0)
API_BASE_URL: Final = "https://api.anthropic.com"

Purpose = Literal["extraction", "note_summary"]
CallStatus = Literal["ok", "refused", "truncated", "api_error", "timeout"]
Effort = Literal["low", "medium", "high"]
RunKind = Literal["production", "eval"]


class MessagesAPI(Protocol):
    def create(self, **kwargs: object) -> Message: ...


@dataclass(frozen=True, slots=True)
class LlmRequest:
    purpose: Purpose
    model: str
    system: str
    user: str
    max_tokens: int
    output_format: type[BaseModel]
    effort: Effort
    thinking_disabled: bool


@dataclass(frozen=True, slots=True)
class CallOutcome:
    status: CallStatus
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    cost_estimated: bool
    output: BaseModel | None
    raw_output: str | None
    refusal_category: str | None
    error: str | None


class CapReached(RuntimeError):  # noqa: N818
    """Spend so far (today's production spend, or the eval run's) plus this call's estimate is
    over the cap. Nothing was sent.
    """

    def __init__(self, spent: Decimal, estimate: Decimal, cap: Decimal) -> None:
        self.spent = spent
        self.estimate = estimate
        self.cap = cap
        super().__init__(f"spend cap reached: spent={spent} estimate={estimate} cap={cap}")


def json_schema_for(output_format: type[BaseModel]) -> dict[str, object]:
    """The schema sent for structured output, made from the class the reply is validated with."""
    schema: dict[str, object] = anthropic.transform_schema(output_format.model_json_schema())
    return schema


def request_bytes(request: LlmRequest) -> int:
    """UTF-8 bytes of everything sent: system prompt, user message and output schema."""
    schema = json.dumps(json_schema_for(request.output_format))
    return sum(len(part.encode("utf-8")) for part in (request.system, request.user, schema))


def _text(response: Message) -> str | None:
    texts = [block.text for block in response.content if block.type == "text"]
    return "".join(texts).replace(NUL, "") if texts else None


def strip_nul[T](value: T) -> T:
    """NUL characters removed from every string, at any depth. Postgres text cannot hold one."""
    if isinstance(value, str):
        return cast(T, value.replace(NUL, ""))
    if isinstance(value, list):
        return cast(T, [strip_nul(v) for v in value])
    if isinstance(value, dict):
        return cast(T, {strip_nul(k): strip_nul(v) for k, v in value.items()})
    return value


def _validated(output_format: type[BaseModel], text: str | None) -> BaseModel | None:
    if text is None:
        return None
    try:
        return output_format.model_validate(strip_nul(json.loads(text)))
    except (ValueError, ValidationError):
        return None


def _usage(response: Message) -> Usage:
    usage = response.usage
    return Usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        cache_write_tokens=usage.cache_creation_input_tokens or 0,
    )


class CappedClient:
    def __init__(
        self,
        api: MessagesAPI,
        *,
        cap_usd: Decimal,
        cap_tz: str,
        eval_run_id: int | None = None,
        prices: Mapping[str, ModelPrice] = PRICES,
        timeout_s: float = EXTRACT_TIMEOUT_S,
    ) -> None:
        """Production mode holds the daily cap. With eval_run_id, the cap is per eval run."""
        ceiling = GOLDEN_HARD_CAP_USD if eval_run_id is not None else HARD_CAP_USD
        if not cap_usd.is_finite() or not Decimal(0) < cap_usd <= ceiling:
            raise ValueError(f"cap_usd must be above 0 and at most {ceiling}")
        self._eval_run_id = eval_run_id
        self._api = api
        self._cap = cap_usd
        self._cap_tz = cap_tz
        self._prices = prices
        self._timeout_s = timeout_s

    @property
    def eval_run_id(self) -> int | None:
        return self._eval_run_id

    @property
    def run_kind(self) -> RunKind:
        return "eval" if self._eval_run_id is not None else "production"

    def estimate(self, request: LlmRequest) -> Decimal:
        price = price_for(request.model, self._prices)
        return estimate_usd(request_bytes(request), request.max_tokens, price)

    def call(
        self,
        conn: Conn,
        request: LlmRequest,
        record: Callable[[CallOutcome], None],
        *,
        fallback: Callable[[CallOutcome, Exception], None] | None = None,
    ) -> CallOutcome:
        """Checks the cap, sends one request and records its cost, all on the caller's transaction.

        record runs in a savepoint. If it raises, fallback records the paid call another way,
        still under the spend lock; with no fallback the error propagates. The caller commits
        after this returns. The spend lock is held until then.
        """
        price = price_for(request.model, self._prices)
        lock_spend(conn)
        if self._eval_run_id is not None:
            spent = spent_in_run_usd(conn, self._eval_run_id)
        else:
            spent = spent_today_usd(conn, self._cap_tz)
        estimate = self.estimate(request)
        if not cap_allows(spent, estimate, self._cap):
            raise CapReached(spent, estimate, self._cap)
        outcome = self._send(request, price)
        try:
            with conn.transaction():
                record(outcome)
        except Exception as exc:
            if fallback is None:
                raise
            log.warning("recording the call failed: %s", type(exc).__name__)
            with conn.transaction():
                fallback(outcome, exc)
        log.info(
            "llm call purpose=%s run_kind=%s model=%s tokens_in=%d tokens_out=%d cost_usd=%s"
            " status=%s",
            request.purpose,
            self.run_kind,
            outcome.model,
            outcome.tokens_in,
            outcome.tokens_out,
            outcome.cost_usd,
            outcome.status,
        )
        return outcome

    def _send(self, request: LlmRequest, price: ModelPrice) -> CallOutcome:
        try:
            response = self._api.create(**self._arguments(request))
        except anthropic.RateLimitError:
            return self._not_billed(request, "rate_limited")
        except anthropic.APIStatusError as exc:
            return self._not_billed(request, f"status={exc.status_code} {type(exc).__name__}")
        except anthropic.APITimeoutError:
            return self._estimated(request, price, "timeout")
        except anthropic.APIConnectionError:
            return self._estimated(request, price, "connection error")
        try:
            return self._outcome(request, response, price)
        except Exception as exc:
            # A 200 the SDK could not read as a message: the work may be done, so charge it.
            return self._estimated(request, price, f"unreadable response {type(exc).__name__}")

    def _not_billed(self, request: LlmRequest, error: str) -> CallOutcome:
        return CallOutcome(
            status="api_error",
            model=request.model,
            tokens_in=0,
            tokens_out=0,
            cost_usd=Decimal(0),
            cost_estimated=False,
            output=None,
            raw_output=None,
            refusal_category=None,
            error=error,
        )

    def _estimated(self, request: LlmRequest, price: ModelPrice, what: str) -> CallOutcome:
        """The API may have done the work, so the call is charged at its full estimate."""
        return CallOutcome(
            status="timeout",
            model=request.model,
            tokens_in=request_bytes(request) + REQUEST_OVERHEAD_TOKENS,
            tokens_out=request.max_tokens,
            cost_usd=estimate_usd(request_bytes(request), request.max_tokens, price),
            cost_estimated=True,
            output=None,
            raw_output=None,
            refusal_category=None,
            error=f"{what}; cost is the estimate",
        )

    def _arguments(self, request: LlmRequest) -> dict[str, Any]:
        """Structured output through create, so a reply that fails validation keeps its usage."""
        arguments: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": [{"role": "user", "content": request.user}],
            "output_config": {
                "effort": request.effort,
                "format": {"type": "json_schema", "schema": json_schema_for(request.output_format)},
            },
            "timeout": self._timeout_s,
        }
        if request.thinking_disabled:
            arguments["thinking"] = dict(thinking_off(request.model))
        return arguments

    def _outcome(self, request: LlmRequest, response: Message, price: ModelPrice) -> CallOutcome:
        usage = _usage(response)
        if usage.cache_read_tokens or usage.cache_write_tokens:
            log.warning(
                "cache tokens reported without a cache request: read=%d write=%d",
                usage.cache_read_tokens,
                usage.cache_write_tokens,
            )
        status: CallStatus = "ok"
        raw_output = _text(response)
        output: BaseModel | None = None
        category: str | None = None
        error: str | None = None
        if response.stop_reason == "refusal":
            status = "refused"
            details = response.stop_details
            category = details.category if details is not None else None
            explanation = details.explanation if details is not None else None
            error = f"refusal category={category}" + (f": {explanation}" if explanation else "")
        elif response.stop_reason == "max_tokens":
            status = "truncated"
            error = "output truncated at max_tokens"
        else:
            output = _validated(request.output_format, raw_output)
            if output is None:
                error = "no valid output"
        return CallOutcome(
            status=status,
            model=response.model,
            tokens_in=usage.prompt_tokens,
            tokens_out=usage.output_tokens,
            cost_usd=cost_usd(usage, price),
            cost_estimated=False,
            output=output,
            raw_output=raw_output,
            refusal_category=category,
            error=error,
        )


def anthropic_api(api_key: str, timeout_s: float) -> MessagesAPI:
    """The SDK's messages resource, with the SDK's own retries off.

    The base URL is fixed, so ANTHROPIC_BASE_URL in the environment cannot send the key and the
    article text elsewhere.
    """
    client = anthropic.Anthropic(
        api_key=api_key, base_url=API_BASE_URL, max_retries=0, timeout=timeout_s
    )
    return cast(MessagesAPI, client.messages)
