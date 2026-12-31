"""Unknown input fields, safe ZIP reading, Croatian and Romanian identifiers."""

import io
import zipfile
from typing import Any

import pytest
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from mcp_einvoicing_core.en16931 import EN16931Invoice
from mcp_einvoicing_core.input_check import find_unknown_fields
from mcp_einvoicing_core.models import TaxIdentifier
from mcp_einvoicing_core.safe_zip import UnsafeArchiveError, read_zip


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")
    a: int = 0


class _Model(BaseModel):
    renamed: int = Field(0, validation_alias=AliasChoices("new_name", "old_name"))
    children: dict[str, _Open] = Field(default_factory=dict)
    either: _Open | list[_Open] | None = None
    free: dict[str, Any] = Field(default_factory=dict)


def test_nested_misspelled_field_is_found():
    data = {"seller": {"adress": {}}, "line_items": [{"line_charges": []}], "nope": 1}

    found = {f.path: f.suggestion for f in find_unknown_fields(EN16931Invoice, data)}

    assert found["seller.adress"] == "address"
    assert "line_items[0].line_charges" in found
    assert "nope" in found
    assert len(found) == 3


def test_aliases_extra_allow_and_containers():
    data = {
        "old_name": 1,
        "renamed": 2,
        "children": {"x": {"anything": 1}},
        "either": [{"a": 1}],
        "free": {"whatever": {"deep": 1}},
    }

    assert [f.path for f in find_unknown_fields(_Model, data)] == ["renamed"]


@pytest.mark.parametrize("oib", ["12345678903", "00000000001", " 12345678903 "])
def test_valid_hr_oib(oib):
    assert TaxIdentifier.validate_hr_oib(oib) == (True, "")


@pytest.mark.parametrize("oib", ["12345678901", "1234567890", "HR12345678903", "1234567890a"])
def test_invalid_hr_oib(oib):
    assert not TaxIdentifier.validate_hr_oib(oib)[0]


def test_ro_cui_format():
    assert all(TaxIdentifier.validate_ro_cui(v)[0] for v in ("18547290", "RO18547290", "ro12"))
    assert not any(
        TaxIdentifier.validate_ro_cui(v)[0] for v in ("", "RO", "12345678901", "DE123", "1 2")
    )


def _zip(entries, compression=zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


def test_read_zip(tmp_path):
    data = _zip([("a.xml", b"<a/>"), ("dir/", b""), ("dir/b.xml", b"<b/>")])
    path = tmp_path / "a.zip"
    path.write_bytes(data)

    assert read_zip(data) == {"a.xml": b"<a/>", "dir/b.xml": b"<b/>"}
    assert read_zip(path) == read_zip(data)


@pytest.mark.parametrize("name", ["../x", "a/../../x", "/etc/passwd", "a\\b", "C:/x"])
def test_unsafe_names_are_refused(name):
    with pytest.raises(UnsafeArchiveError):
        read_zip(_zip([(name, b"1")]))


@pytest.mark.parametrize(
    "limits",
    [
        {"max_entries": 1},
        {"max_entry_size": 99},
        {"max_total_size": 150},
        {"max_archive_size": 10},
        {"max_name_length": 3},
    ],
)
def test_limits(limits):
    with pytest.raises(UnsafeArchiveError):
        read_zip(_zip([("a.xml", b"0" * 100), ("b.xml", b"0" * 100)]), **limits)


def test_symlinks_duplicates_and_damage_are_refused():
    link = zipfile.ZipInfo("link")
    link.external_attr = 0o120777 << 16
    with pytest.raises(UnsafeArchiveError, match="symbolic link"):
        read_zip(_zip([(link, b"/etc")]))
    with pytest.warns(UserWarning):
        duplicated = _zip([("a", b"1"), ("a", b"2")])
    with pytest.raises(UnsafeArchiveError, match="Duplicate"):
        read_zip(duplicated)
    with pytest.raises(UnsafeArchiveError, match="cannot be read"):
        read_zip(b"not a zip")
    damaged = _zip([("a", b"hello")], zipfile.ZIP_STORED).replace(b"hello", b"hellp")
    with pytest.raises(UnsafeArchiveError, match="cannot be read"):
        read_zip(damaged)
