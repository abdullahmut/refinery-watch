"""Every test runs with no model API credentials and no route to the model API."""

import os
from typing import Any, Final

import httpx2
import pytest
from tests.netguard import NetworkBlocked

SDK_PREFIX: Final = "ANTHROPIC_"
CLOSED_PORT_URL: Final = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def no_model_api(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [n for n in os.environ if n.upper().startswith(SDK_PREFIX)]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", CLOSED_PORT_URL)

    def send(self: httpx2.Client, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        raise NetworkBlocked(f"model API request blocked: {request.url.host}")

    async def send_async(
        self: httpx2.AsyncClient, request: httpx2.Request, **kwargs: Any
    ) -> httpx2.Response:
        raise NetworkBlocked(f"model API request blocked: {request.url.host}")

    monkeypatch.setattr(httpx2.Client, "send", send)
    monkeypatch.setattr(httpx2.AsyncClient, "send", send_async)
