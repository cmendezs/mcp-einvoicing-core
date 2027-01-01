"""Behaviour needed for Factur-X 1.10 / ZUGFeRD 2.6 documents."""

from __future__ import annotations

import io
import re
from decimal import Decimal
from pathlib import Path

import pikepdf
import pytest

import mcp_einvoicing_core
from mcp_einvoicing_core.pdf import PDFEmbedder
from mcp_einvoicing_core.testing import InvoiceFixtureFactory
from mcp_einvoicing_core.wire_formats import EN16931CIIParser, EN16931CIISerializer

_EN16931_URN = "urn:cen.eu:en16931:2017"
_XML = b"<Invoice/>"


def _price(amount: str, basis: str, type_code: str | None) -> str:
    code = f"<ram:TypeCode>{type_code}</ram:TypeCode>" if type_code else ""
    return (
        "<ram:NetPriceProductTradePrice>"
        f"{code}<ram:ChargeAmount>{amount}</ram:ChargeAmount>"
        f"<ram:BasisQuantity>{basis}</ram:BasisQuantity>"
        "</ram:NetPriceProductTradePrice>"
    )


def _parse_with_prices(*prices: str):
    invoice = InvoiceFixtureFactory.invoice(
        _EN16931_URN, line_items=[InvoiceFixtureFactory.line_item()]
    )
    xml = EN16931CIISerializer().serialize(invoice).decode()
    xml, count = re.subn(
        r"<ram:NetPriceProductTradePrice>.*?</ram:NetPriceProductTradePrice>",
        "".join(prices),
        xml,
        flags=re.DOTALL,
    )
    assert count == 1
    return EN16931CIIParser().parse(xml.encode()).line_items[0]


class TestSeveralNetPrices:
    """EXTENDED allows up to three net prices; BT-146 is the one without TypeCode."""

    def test_price_without_type_code_is_read(self) -> None:
        line = _parse_with_prices(
            _price("80.00", "10", "AAL"),
            _price("90.00", "10", "AAK"),
            _price("10.00", "1", None),
        )
        assert line.unit_price == Decimal("10.00")
        assert line.unit_price_base_quantity == Decimal("1")

    def test_basis_quantity_comes_from_the_same_price(self) -> None:
        line = _parse_with_prices(
            _price("80.00", "10", "AAL"),
            "<ram:NetPriceProductTradePrice><ram:ChargeAmount>100.00</ram:ChargeAmount>"
            "</ram:NetPriceProductTradePrice>",
        )
        assert line.unit_price == Decimal("100.00")
        assert line.unit_price_base_quantity == Decimal("1")

    def test_first_price_is_kept_when_all_have_a_type_code(self) -> None:
        line = _parse_with_prices(_price("80.00", "10", "AAK"))
        assert line.unit_price == Decimal("80.00")


def _blank_pdf() -> bytes:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _embedded_stream(pdf: pikepdf.Pdf) -> pikepdf.Stream:
    return pdf.Root["/AF"][0]["/EF"]["/F"]


class TestEmbeddedFile:
    def test_mime_type_is_text_xml(self) -> None:
        hybrid = PDFEmbedder.embed(_blank_pdf(), _XML)
        with pikepdf.open(io.BytesIO(hybrid)) as pdf:
            assert str(_embedded_stream(pdf)["/Subtype"]) == "/text/xml"
        # "/" written once as #2F, as the PDF name syntax requires
        assert b"application#232Fxml" not in hybrid

    def test_params_has_a_modification_date(self) -> None:
        hybrid = PDFEmbedder.embed(_blank_pdf(), _XML)
        with pikepdf.open(io.BytesIO(hybrid)) as pdf:
            params = _embedded_stream(pdf)["/Params"]
            assert re.fullmatch(r"D:\d{14}Z", str(params["/ModDate"]))
            assert int(params["/Size"]) == len(_XML)


class TestXmpVersion:
    def test_default_stays_1_0(self) -> None:
        hybrid = PDFEmbedder.embed(_blank_pdf(), _XML, xmp_profile="EN 16931")
        assert PDFEmbedder.identify(hybrid)["version"] == "1.0"

    def test_xrechnung_hybrid_can_state_3_0(self) -> None:
        hybrid = PDFEmbedder.embed(
            _blank_pdf(),
            _XML,
            filename="xrechnung.xml",
            xmp_profile="XRECHNUNG",
            xmp_version="3.0",
        )
        assert PDFEmbedder.identify(hybrid)["version"] == "3.0"


@pytest.mark.parametrize("module", ["en16931.py", "profile_registry.py", "testing.py"])
def test_examples_give_the_en16931_profile_urn(module: str) -> None:
    source = Path(mcp_einvoicing_core.__file__).with_name(module).read_text(encoding="utf-8")
    assert "#compliant#urn:factur-x.eu:1p0:en16931" not in source
    assert _EN16931_URN in source
