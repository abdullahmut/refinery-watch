"""The one way to call the model API: cap check first, cost recorded in the same transaction."""

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol, cast

import anthropic
from anthropic.types import ParsedMessage
from pydantic import BaseModel

from refinery_watch.db.connect import Conn
from refinery_watch.llm.pricing import (
    EXTRACT_TIMEOUT_S,
    PRICES,
    ModelPrice,
    Usage,
    cost_usd,
    estimate_usd,
    price_for,
    thinking_off,
)
from refinery_watch.llm.spend import cap_allows, lock_spend, spent_today_usd

log = logging.getLogger(__name__)

Purpose = Literal["extraction", "note_summary"]
CallStatus = Literal["ok", "refused", "truncated", "api_error", "timeout"]
Effort = Literal["low", "medium", "high"]


class MessagesAPI(Protocol):
    def parse(self, **kwargs: object) -> ParsedMessage[BaseModel]: ...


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
    """Today's spend plus this call's estimate is over the cap. Nothing was sent."""

    def __init__(self, spent: Decimal, estimate: Decimal, cap: Decimal) -> None:
        self.spent = spent
        self.estimate = estimate
        self.cap = cap
        super().__init__(f"spend cap reached: spent={spent} estimate={estimate} cap={cap}")


def request_bytes(request: LlmRequest) -> int:
    """UTF-8 bytes of everything sent: system prompt, user message and output schema."""
    schema = json.dumps(request.output_format.model_json_schema())
    return sum(len(part.encode("utf-8")) for part in (request.system, request.user, schema))


def _text(response: ParsedMessage[BaseModel]) -> str | None:
    texts = [block.text for block in response.content if block.type == "text"]
    return "".join(texts) if texts else None


def _usage(response: ParsedMessage[BaseModel]) -> Usage:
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
        prices: Mapping[str, ModelPrice] = PRICES,
        timeout_s: float = EXTRACT_TIMEOUT_S,
    ) -> None:
        self._api = api
        self._cap = cap_usd
        self._cap_tz = cap_tz
        self._prices = prices
        self._timeout_s = timeout_s

    def estimate(self, request: LlmRequest) -> Decimal:
        price = price_for(request.model, self._prices)
        return estimate_usd(request_bytes(request), request.max_tokens, price)

    def call(
        self, conn: Conn, request: LlmRequest, record: Callable[[CallOutcome], None]
    ) -> CallOutcome:
        """Checks the cap, sends one request and records its cost, all on the caller's transaction.

        The caller commits after this returns. The spend lock is held until then.
        """
        price = price_for(request.model, self._prices)
        lock_spend(conn)
        spent = spent_today_usd(conn, self._cap_tz)
        estimate = self.estimate(request)
        if not cap_allows(spent, estimate, self._cap):
            raise CapReached(spent, estimate, self._cap)
        response = self._api.parse(**self._arguments(request))
        outcome = self._outcome(request, response, price)
        record(outcome)
        log.info(
            "llm call purpose=%s model=%s tokens_in=%d tokens_out=%d cost_usd=%s status=%s",
            request.purpose,
            outcome.model,
            outcome.tokens_in,
            outcome.tokens_out,
            outcome.cost_usd,
            outcome.status,
        )
        return outcome

    def _arguments(self, request: LlmRequest) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": [{"role": "user", "content": request.user}],
            "output_format": request.output_format,
            "output_config": {"effort": request.effort},
            "timeout": self._timeout_s,
        }
        if request.thinking_disabled:
            arguments["thinking"] = dict(thinking_off(request.model))
        return arguments

    def _outcome(
        self, request: LlmRequest, response: ParsedMessage[BaseModel], price: ModelPrice
    ) -> CallOutcome:
        usage = _usage(response)
        if usage.cache_read_tokens or usage.cache_write_tokens:
            log.warning(
                "cache tokens reported without a cache request: read=%d write=%d",
                usage.cache_read_tokens,
                usage.cache_write_tokens,
            )
        status: CallStatus = "ok"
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
            parsed = response.parsed_output
            if isinstance(parsed, request.output_format):
                output = parsed
            else:
                error = "no valid parsed output"
        return CallOutcome(
            status=status,
            model=response.model,
            tokens_in=usage.prompt_tokens,
            tokens_out=usage.output_tokens,
            cost_usd=cost_usd(usage, price),
            cost_estimated=False,
            output=output,
            raw_output=_text(response),
            refusal_category=category,
            error=error,
        )


def anthropic_api(api_key: str, timeout_s: float) -> MessagesAPI:
    """The SDK's messages resource, with the SDK's own retries off."""
    client = anthropic.Anthropic(api_key=api_key, max_retries=0, timeout=timeout_s)
    return cast(MessagesAPI, client.messages)
