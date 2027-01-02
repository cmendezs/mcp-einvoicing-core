"""A 401 on a static bearer token is reported as the server's error."""

from __future__ import annotations

import httpx
import pytest

from mcp_einvoicing_core.exceptions import PlatformError
from mcp_einvoicing_core.http_client import AuthMode, BaseEInvoicingClient


async def test_the_server_error_is_raised_and_the_token_is_kept() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["authorization"])
        return httpx.Response(401, json={"message": "token expired"})

    client = BaseEInvoicingClient(
        base_url="https://api.example.test",
        auth_mode=AuthMode.BEARER_TOKEN,
        oauth_config=None,
        static_bearer_token="tok",
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    for _ in range(2):
        with pytest.raises(PlatformError, match="token expired") as caught:
            await client.request("GET", "/x")
        assert caught.value.status_code == 401
        assert caught.value.response_body == b'{"message":"token expired"}'
    client.invalidate_token()
    with pytest.raises(PlatformError, match="token expired"):
        await client.request("GET", "/x")

    assert calls == ["Bearer tok"] * 3
