"""The optional UBL fields of EN16931ExtendedInvoice."""

import base64
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

from mcp_einvoicing_core.en16931 import (
    EN16931Address,
    EN16931Attachment,
    EN16931ExtendedInvoice,
    EN16931ExtendedLineItem,
    EN16931Invoice,
    EN16931ItemClassification,
    EN16931Party,
    EN16931SellerContact,
    EN16931Tax,
)
from mcp_einvoicing_core.exceptions import DocumentGenerationError
from mcp_einvoicing_core.wire_formats import (
    EN16931ExtendedUBLParser,
    EN16931ExtendedUBLSerializer,
    EN16931UBLSerializer,
)

_XSD = Path(__file__).parent / "fixtures" / "ubl-2.1" / "maindoc"
_ADDRESS = EN16931Address(line_one="Ulica 1", city="Zagreb", postcode="10000", country_code="HR")
_EXTENSION = '<x:Data xmlns:x="urn:test"><x:Flag>true</x:Flag></x:Data>'


def _plain(**extra) -> dict:
    return {
        "profile": "urn:cen.eu:en16931:2017",
        "invoice_number": "1",
        "invoice_date": date(2026, 1, 2),
        "due_date": date(2026, 2, 2),
        "project_reference": "P",
        "note": "first",
        "seller": EN16931Party(name="S", address=_ADDRESS, vat_id="HR12345678903"),
        "buyer": EN16931Party(name="B", address=_ADDRESS),
        "sum_of_line_net_amounts": Decimal("10"),
        "tax_exclusive_amount": Decimal("10"),
        "tax_total": Decimal("2.5"),
        "tax_inclusive_amount": Decimal("12.5"),
        "amount_due": Decimal("12.5"),
        "tax_lines": [EN16931Tax(category="S", rate=25, taxable_amount=10, tax_amount=2.5)],
        "line_items": [
            EN16931ExtendedLineItem(
                line_id="1",
                name="Item",
                quantity=1,
                unit_code="H87",
                unit_price=10,
                line_net_amount=10,
                tax_category="S",
                tax_rate=25,
                seller_article_id="s",
                buyer_article_id="b",
            )
        ],
        **extra,
    }


def _full(**extra) -> EN16931ExtendedInvoice:
    data = _plain(
        issue_time=time(12, 30, 5),
        copy_indicator=False,
        additional_notes=["second", "third"],
        tax_point_date_code="35",
        seller_additional_legal_info="Share capital 1",
        seller_contact=EN16931SellerContact(id="12345678903", name="Operator"),
        tax_representative=EN16931Party(name="Rep", address=_ADDRESS, vat_id="HR00000000001"),
        attachments=[
            EN16931Attachment(
                id="A1",
                description="Timesheet",
                content_base64=base64.b64encode(b"%PDF").decode(),
                mime_code="application/pdf",
                filename="t.pdf",
            ),
            EN16931Attachment(id="A2", external_uri="https://example.com/a"),
            EN16931Attachment(id="OBJ", document_type_code="130"),
        ],
        ubl_extensions=[_EXTENSION],
    )
    data["line_items"][0].classifications = [
        EN16931ItemClassification(code="62.01.11", list_id="CG", list_version_id="2025")
    ]
    return EN16931ExtendedInvoice(**(data | extra))


def _schema(name: str) -> etree.XMLSchema:
    path = _XSD / f"UBL-{name}-2.1.xsd"
    if not path.is_file():
        pytest.skip(f"{path.name} is not among the fixtures")
    return etree.XMLSchema(etree.parse(str(path)))


@pytest.mark.parametrize(("type_code", "root"), [("380", "Invoice"), ("381", "CreditNote")])
def test_round_trip(type_code, root):
    invoice = _full(invoice_type_code=type_code)

    xml = EN16931ExtendedUBLSerializer().serialize(invoice)
    parsed = EN16931ExtendedUBLParser().parse(xml)

    assert EN16931ExtendedUBLSerializer().serialize(parsed) == xml
    added = set(EN16931ExtendedInvoice.model_fields) - set(EN16931Invoice.model_fields)
    for name in added - {"ubl_extensions"}:
        assert getattr(parsed, name) == getattr(invoice, name), name
    assert parsed.line_items[0].classifications == invoice.line_items[0].classifications
    assert etree.fromstring(parsed.ubl_extensions[0].encode()).findtext("{urn:test}Flag") == "true"


@pytest.mark.parametrize(("type_code", "root"), [("380", "Invoice"), ("381", "CreditNote")])
def test_output_is_schema_valid(type_code, root):
    schema = _schema(root)

    xml = EN16931ExtendedUBLSerializer().serialize(_full(invoice_type_code=type_code))

    schema.assertValid(etree.fromstring(xml))


def test_unset_fields_add_nothing():
    data = _plain()
    data["line_items"][0].buyer_article_id = None
    invoice = EN16931ExtendedInvoice(**data)

    assert EN16931ExtendedUBLSerializer().serialize(invoice) == EN16931UBLSerializer().serialize(
        invoice
    )


def test_base_serializer_ignores_the_optional_fields():
    plain = EN16931ExtendedInvoice(**_plain())

    assert EN16931UBLSerializer().serialize(_full()) == EN16931UBLSerializer().serialize(plain)


def test_tax_point_code_without_billing_period_and_bad_input():
    xml = EN16931ExtendedUBLSerializer().serialize(
        EN16931ExtendedInvoice(**_plain(tax_point_date_code="3"))
    )
    assert EN16931ExtendedUBLParser().parse(xml).tax_point_date_code == "3"

    with pytest.raises(DocumentGenerationError):
        EN16931ExtendedUBLSerializer().serialize(
            EN16931ExtendedInvoice(**_plain(ubl_extensions=["<broken"]))
        )
    with pytest.raises(ValueError):
        EN16931ExtendedInvoice(**_plain(note=None, additional_notes=["x"]))
    with pytest.raises(ValueError):
        EN16931Attachment(id="1", content_base64="@@", mime_code="a/b", filename="f")
