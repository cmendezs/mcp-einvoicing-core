"""GS1 GLN check digit (Peppol scheme 0088)."""

import pytest

from mcp_einvoicing_core.models import TaxIdentifier


@pytest.mark.parametrize("gln", ["5412345000013", " 4000001123452 "])
def test_valid_gln(gln: str) -> None:
    assert TaxIdentifier.validate_gln(gln) == (True, "")


@pytest.mark.parametrize(
    ("gln", "message"),
    [
        ("5412345000014", "check digit"),
        ("541234500001", "13 digits"),
        ("54123450000130", "13 digits"),
        ("541234500001A", "13 digits"),
    ],
)
def test_invalid_gln(gln: str, message: str) -> None:
    valid, error = TaxIdentifier.validate_gln(gln)
    assert not valid
    assert message in error
