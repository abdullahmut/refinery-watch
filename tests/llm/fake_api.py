"""A fake of the SDK's messages resource. Answers come from a queue; no request is sent."""

from collections.abc import Callable
from typing import Any

from anthropic.types import Message, ParsedMessage
from pydantic import BaseModel

Answer = dict[str, Any] | BaseException


def response(
    text: str | None = '{"a": 1, "b": "x"}',
    *,
    parsed: BaseModel | None = None,
    stop_reason: str = "end_turn",
    input_tokens: int = 1500,
    output_tokens: int = 300,
    cache_read: int | None = None,
    cache_write: int | None = None,
    thinking_first: bool = False,
    refusal_category: str | None = None,
    refusal_explanation: str | None = None,
    model: str = "claude-haiku-5-5",
) -> dict[str, Any]:
    """A Messages API response body, as the SDK would see it."""
    content: list[dict[str, Any]] = []
    if thinking_first:
        content.append({"type": "thinking", "thinking": "", "signature": "sig"})
    if text is not None:
        block: dict[str, Any] = {"type": "text", "text": text}
        if parsed is not None:
            block["parsed_output"] = parsed
        content.append(block)
    stop_details = None
    if stop_reason == "refusal":
        stop_details = {
            "type": "refusal",
            "category": refusal_category,
            "explanation": refusal_explanation,
        }
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "stop_reason": stop_reason,
        "stop_details": stop_details,
        "stop_sequence": None,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
        },
        "content": content,
    }


class FakeMessagesAPI:
    """Serves queued answers to parse and create, and keeps every call's arguments.

    An answer is a response body or an exception to raise. `before` runs at the start of
    every call, so a test can check the caller's state at the moment it would send.
    """

    def __init__(self, *answers: Answer) -> None:
        self.answers: list[Answer] = list(answers)
        self.calls: list[dict[str, Any]] = []
        self.methods: list[str] = []
        self.before: Callable[[], None] | None = None

    def _next(self, method: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        if self.before is not None:
            self.before()
        self.methods.append(method)
        self.calls.append(kwargs)
        if not self.answers:
            raise AssertionError("the fake API has no answer queued")
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def parse(self, **kwargs: Any) -> ParsedMessage[BaseModel]:
        body = self._next("parse", kwargs)
        model: type[BaseModel] = kwargs["output_format"]
        parsed: ParsedMessage[BaseModel] = ParsedMessage[model].model_validate(body)  # type: ignore[valid-type]
        return parsed

    def create(self, **kwargs: Any) -> Message:
        body = self._next("create", kwargs)
        plain = {
            **body,
            "content": [
                {k: v for k, v in block.items() if k != "parsed_output"}
                for block in body["content"]
            ],
        }
        return Message.model_validate(plain)
