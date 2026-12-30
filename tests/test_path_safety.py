"""Tests for path and URL containment helpers."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from mcp_einvoicing_core import UnsafePathError, resolve_within, safe_path_segment
from mcp_einvoicing_core.http_client import AuthMode, BaseEInvoicingClient
from mcp_einvoicing_core.path_safety import reject_dot_segments


@pytest.mark.parametrize("value", ["a", "IT01234567890_00001.xml", "a-b_c.d", "x" * 128])
def test_segment_accepts_ordinary_identifiers(value: str) -> None:
    assert safe_path_segment(value) == value


@pytest.mark.parametrize(
    "value",
    ["", ".", "..", "../a", "a/b", "a\\b", "a..b", "a\n", "a\x00", "a?b", "a#b", "%2e%2e", "/a"]
    + ["x" * 129, None, 1],
)
def test_segment_rejects_unsafe_values(value: object) -> None:
    with pytest.raises(UnsafePathError, match="Invalid flow ID"):
        safe_path_segment(value, "flow ID")  # type: ignore[arg-type]


def test_segment_custom_pattern() -> None:
    assert safe_path_segment("NFS12", pattern=r"^NFS\d{2}$") == "NFS12"
    for bad in ("NFS1", "NFS12\n", "xNFS12"):
        with pytest.raises(UnsafePathError):
            safe_path_segment(bad, pattern=r"^NFS\d{2}$")


@pytest.mark.parametrize("value", ["..", "../a", "a/b", "a\\b", "a\x00", "."])
def test_permissive_pattern_still_rejects_traversal(value: str) -> None:
    with pytest.raises(UnsafePathError):
        safe_path_segment(value, pattern=r"(?s).*")


def test_resolve_within_accepts_new_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    assert resolve_within(root, "a.dat") == root.resolve() / "a.dat"


@pytest.mark.parametrize("name", ["../a", "", ".", "/etc/passwd", "a\x00b", "b/../../a"])
def test_resolve_within_rejects_escape(tmp_path: Path, name: str) -> None:
    with pytest.raises(UnsafePathError):
        resolve_within(tmp_path / "root", name)


def test_resolve_within_rejects_sibling_with_same_prefix(tmp_path: Path) -> None:
    with pytest.raises(UnsafePathError):
        resolve_within(tmp_path / "root", "../root-other/a")


def test_resolve_within_rejects_symlink_out(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(tmp_path / "outside")
    with pytest.raises(UnsafePathError):
        resolve_within(root, "link")


@pytest.mark.parametrize("path", ["/v1/flows/a..b", "/v1/x?next=../y", "/v1/file.xml", "", "/a#.."])
def test_dot_segment_guard_accepts(path: str) -> None:
    reject_dot_segments(path)


@pytest.mark.parametrize(
    "path", ["/a/../b", "/a/..", "/a/%2e%2E/b", "/a/..%2fb", "/a\\..\\b", "/a/./b"]
)
def test_dot_segment_guard_rejects(path: str) -> None:
    with pytest.raises(UnsafePathError):
        reject_dot_segments(path)


async def test_client_sends_nothing_for_dot_segments() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    client = BaseEInvoicingClient(base_url="https://api.example/v1", auth_mode=AuthMode.NONE)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(UnsafePathError):
        await client.request("DELETE", "/webhooks/../flows/1")
    assert sent == []
    await client.request("GET", "/webhooks/1")
    assert [str(r.url) for r in sent] == ["https://api.example/v1/webhooks/1"]
