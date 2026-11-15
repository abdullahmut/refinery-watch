import asyncio
import os
from collections.abc import Iterator

import anthropic
import httpx2
import pytest
from tests.conftest import CLOSED_PORT_URL, SDK_PREFIX
from tests.netguard import NetworkBlocked

PLANTED = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_AWS_API_KEY",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_ANY_NEW_KEY",
)


@pytest.fixture(scope="module", autouse=True)
def planted_credentials() -> Iterator[None]:
    """Module scope, so these are set before the function-scoped guard runs."""
    with pytest.MonkeyPatch.context() as patch:
        for name in PLANTED:
            patch.setenv(name, "planted-value")
        assert all(os.environ.get(name) == "planted-value" for name in PLANTED)
        yield


def test_no_sdk_variable_survives_the_guard() -> None:
    assert [name for name in PLANTED if name in os.environ] == []
    left = [n for n in os.environ if n.upper().startswith(SDK_PREFIX)]
    assert left == ["ANTHROPIC_BASE_URL"]


def test_base_url_is_a_closed_loopback_port() -> None:
    assert os.environ["ANTHROPIC_BASE_URL"] == CLOSED_PORT_URL


def test_sync_send_is_blocked() -> None:
    with httpx2.Client() as client, pytest.raises(NetworkBlocked):
        client.get("https://api.anthropic.com/v1/messages")


def test_async_send_is_blocked() -> None:
    async def go() -> None:
        async with httpx2.AsyncClient() as client:
            await client.get("https://api.anthropic.com/v1/messages")

    with pytest.raises(NetworkBlocked):
        asyncio.run(go())


def test_sdk_client_never_reaches_the_network() -> None:
    client = anthropic.Anthropic(api_key="test-key", max_retries=0)
    assert str(client.base_url).startswith(CLOSED_PORT_URL)
    with pytest.raises((NetworkBlocked, anthropic.APIConnectionError)) as info:
        client.messages.create(
            model="claude-haiku-5-5",
            max_tokens=1,
            messages=[{"role": "user", "content": "x"}],
        )
    blocked: BaseException = info.value
    while not isinstance(blocked, NetworkBlocked) and blocked.__cause__ is not None:
        blocked = blocked.__cause__
    assert isinstance(blocked, NetworkBlocked)
