"""Every test runs with no model API credentials and no route to the model API."""

from typing import Any, Final

import httpx2
import pytest
from tests.netguard import NetworkBlocked

CREDENTIAL_VARS: Final = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
    "ANTHROPIC_IDENTITY_TOKEN",
)
CLOSED_PORT_URL: Final = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def no_model_api(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in CREDENTIAL_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", CLOSED_PORT_URL)

    def send(self: httpx2.Client, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        raise NetworkBlocked(f"model API request blocked: {request.url.host}")

    async def send_async(
        self: httpx2.AsyncClient, request: httpx2.Request, **kwargs: Any
    ) -> httpx2.Response:
        raise NetworkBlocked(f"model API request blocked: {request.url.host}")

    monkeypatch.setattr(httpx2.Client, "send", send)
    monkeypatch.setattr(httpx2.AsyncClient, "send", send_async)
