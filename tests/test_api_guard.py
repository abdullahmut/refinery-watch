import asyncio
import os

import anthropic
import httpx2
import pytest
from tests.conftest import CLOSED_PORT_URL, CREDENTIAL_VARS
from tests.netguard import NetworkBlocked


def test_no_credential_is_in_the_environment() -> None:
    assert [name for name in CREDENTIAL_VARS if name in os.environ] == []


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
