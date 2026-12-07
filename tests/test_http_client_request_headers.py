"""Request-specific headers on BaseEInvoicingClient."""

from __future__ import annotations

import httpx

from mcp_einvoicing_core.http_client import AuthMode, BaseEInvoicingClient


def _client(handler: httpx.MockTransport) -> BaseEInvoicingClient:
    client = BaseEInvoicingClient(
        base_url="https://api.example.test",
        auth_mode=AuthMode.BEARER_TOKEN,
        oauth_config=None,
        static_bearer_token="tok",
    )
    client._client = httpx.AsyncClient(transport=handler)
    return client


async def test_extra_headers_are_sent_without_replacing_client_headers() -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200, json={})

    client = _client(httpx.MockTransport(handler))
    await client.request(
        "GET", "/x", headers={"x-continuation-token": "abc", "authorization": "Bearer other"}
    )

    assert seen[0]["x-continuation-token"] == "abc"
    assert seen[0].get_list("authorization") == ["Bearer tok"]


async def test_extra_headers_survive_retry(monkeypatch) -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        status = 503 if len(seen) == 1 else 200
        return httpx.Response(status, json={}, headers={"Retry-After": "0"})

    client = _client(httpx.MockTransport(handler))
    await client.request("GET", "/x", headers={"x-continuation-token": "abc"})

    assert [h["x-continuation-token"] for h in seen] == ["abc", "abc"]
