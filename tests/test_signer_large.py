"""The signer service and client must carry documents above asyncio's 64 KiB line limit."""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from mcp_einvoicing_core import signer_service
from mcp_einvoicing_core.digital_signature import XAdESEPESSigner, XAdESSignerConfig
from mcp_einvoicing_core.signer_client import SignerClient, SignerError
from mcp_einvoicing_core.signer_service import _SignerService
from tests.test_digital_signature import _generate_test_p12


@pytest.fixture()
async def socket_path() -> AsyncIterator[str]:
    # A short directory: Unix socket paths are limited to about 100 characters.
    with tempfile.TemporaryDirectory() as directory:
        p12 = Path(directory) / "s.p12"
        _generate_test_p12(p12)
        path = str(Path(directory) / "s.sock")
        service = _SignerService(str(p12), "test", "token", path)
        task = asyncio.create_task(service.start())
        while not Path(path).exists():
            await asyncio.sleep(0.01)
        yield path
        task.cancel()


def _document(size: int) -> bytes:
    return b"<Invoice><Note>" + b"x" * size + b"</Note></Invoice>"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [30_000, 47_000, 60_000, 200_000, 5_000_000])
async def test_sign_large_document(socket_path: str, size: int) -> None:
    signed = await SignerClient(socket_path, "token").sign(_document(size))
    assert XAdESEPESSigner(XAdESSignerConfig("")).verify(signed) is True


@pytest.mark.asyncio
async def test_cades_large_document(socket_path: str) -> None:
    signed = await SignerClient(socket_path, "token").sign(
        _document(200_000), algorithm="cades-bes"
    )
    assert len(signed) > 200_000


@pytest.mark.asyncio
async def test_request_above_the_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch, socket_path: str
) -> None:
    # The limit is read when the service starts, so restart one with a small limit.
    monkeypatch.setattr(signer_service, "_MAX_REQUEST_BYTES", 100_000)
    with tempfile.TemporaryDirectory() as directory:
        p12 = Path(directory) / "s.p12"
        _generate_test_p12(p12)
        path = str(Path(directory) / "s.sock")
        task = asyncio.create_task(_SignerService(str(p12), "test", "token", path).start())
        while not Path(path).exists():
            await asyncio.sleep(0.01)
        try:
            client = SignerClient(path, "token")
            for size in (100_000, 2_000_000):
                with pytest.raises(SignerError, match="request too large"):
                    await client.sign(_document(size))
            assert await client.sign(_document(1_000))
        finally:
            task.cancel()


@pytest.mark.asyncio
async def test_response_above_the_client_limit_raises_signer_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_einvoicing_core import signer_client

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(json.dumps({"result": {"pad": "x" * 200_000}}).encode() + b"\n")
        writer.close()

    monkeypatch.setattr(signer_client, "_MAX_RESPONSE_BYTES", 100_000, raising=False)
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "s.sock")
        async with await asyncio.start_unix_server(answer, path=path):
            with pytest.raises(SignerError, match="response"):
                await SignerClient(path, "token").sign(b"<a/>")
