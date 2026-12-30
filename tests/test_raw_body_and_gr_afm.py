"""Raw request bodies on BaseEInvoicingClient and the Greek AFM shape check."""

from __future__ import annotations

import pytest
from pytest_httpx import HTTPXMock

from mcp_einvoicing_core.http_client import BaseEInvoicingClient
from mcp_einvoicing_core.models import TaxIdentifier


async def test_request_sends_raw_content(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url="https://api.example.test/send", text="ok")
    async with BaseEInvoicingClient("https://api.example.test") as client:
        await client.request(
            "POST", "/send", content=b"<a/>", headers={"Content-Type": "application/xml"}
        )
    request = httpx_mock.get_request()
    assert request is not None
    assert request.content == b"<a/>"
    assert request.headers["Content-Type"] == "application/xml"


async def test_content_cannot_be_combined_with_json() -> None:
    async with BaseEInvoicingClient("https://api.example.test") as client:
        with pytest.raises(ValueError, match="content"):
            await client.request("POST", "/send", content=b"<a/>", json={})


@pytest.mark.parametrize("value", ["123456789", " 000000000 "])
def test_gr_afm_accepts_nine_digits(value: str) -> None:
    assert TaxIdentifier.validate_gr_afm(value) == (True, "")


@pytest.mark.parametrize("value", ["12345678", "1234567890", "EL123456789", "12345678A", ""])
def test_gr_afm_rejects_other_shapes(value: str) -> None:
    ok, error = TaxIdentifier.validate_gr_afm(value)
    assert not ok
    assert "9 digits" in error
