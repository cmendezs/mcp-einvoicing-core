"""The PINT delivery, line, reference and exemption reason fields in UBL."""

from pathlib import Path

import pytest
from lxml import etree

from mcp_einvoicing_core.en16931 import EN16931ExtendedInvoice, EN16931PintInvoice
from mcp_einvoicing_core.wire_formats import (
    EN16931ExtendedUBLParser,
    EN16931ExtendedUBLSerializer,
)

_XSD = Path(__file__).parent / "fixtures" / "ubl-2.1" / "maindoc"
_NS = {
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}


class _Parser(EN16931ExtendedUBLParser):
    _invoice_model = EN16931PintInvoice
    _read_pint_details = True


def _data(type_code: str = "380") -> dict:
    party = {
        "name": "Seller",
        "address": {"line_one": "1", "city": "c", "postcode": "1", "country_code": "OM"},
    }
    return {
        "profile": "urn:x",
        "invoice_number": "1",
        "invoice_date": "2026-01-01",
        "invoice_type_code": type_code,
        "currency_code": "EUR",
        "seller": party,
        "buyer": party,
        "preceding_invoice_reference": "P-1",
        "preceding_invoice_date": "2025-12-01",
        "preceding_invoice_uuid": "11111111-1111-1111-1111-111111111111",
        "preceding_invoice_status_code": "CAN",
        "delivery_date": "2026-01-02",
        "delivery": {
            "party_name": "Receiver",
            "location_id": "12345678",
            "location_scheme_id": "0248",
            "address": {
                "line_one": "a",
                "line_two": "b",
                "line_three": "c",
                "city": "d",
                "postcode": "e",
                "region": "f",
                "country_subentity_code": "g",
                "country_code": "AU",
            },
            "terms_id": "CIF",
            "terms_scheme_id": "Incoterms",
            "shipment_id": "BL-1",
            "shipment_delivery_date": "2026-01-03",
        },
        "attachments": [{"id": "PRE-1", "document_type_code": "PDR", "uuid": "u-1"}],
        "allowances_charges": [
            {
                "is_charge": False,
                "amount": 1,
                "tax_category": "E",
                "tax_rate": 0,
                "exemption_reason_code": "VATEX-OM-01",
                "exemption_reason": "Exempt",
            }
        ],
        "line_items": [
            {
                "line_id": "1",
                "name": "x",
                "quantity": 1,
                "unit_code": "C62",
                "unit_price": 10,
                "line_net_amount": 10,
                "tax_category": "S",
                "tax_rate": 5,
                "origin_country_code": "IN",
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "classifications": [{"code": "1", "list_id": "HS"}],
            }
        ],
        "tax_lines": [{"category": "S", "rate": 5, "taxable_amount": 10, "tax_amount": "0.5"}],
        "sum_of_line_net_amounts": 10,
        "allowances_total": 1,
        "tax_exclusive_amount": 9,
        "tax_total": "0.5",
        "tax_inclusive_amount": "9.5",
        "amount_due": "9.5",
    }


def _schema(root_name: str) -> etree.XMLSchema:
    return etree.XMLSchema(etree.parse(str(_XSD / f"UBL-{root_name}-2.1.xsd")))


@pytest.mark.parametrize(("type_code", "root_name"), [("380", "Invoice"), ("381", "CreditNote")])
def test_the_fields_are_schema_valid_and_read_back(type_code: str, root_name: str) -> None:
    invoice = EN16931PintInvoice.model_validate(_data(type_code))
    xml = EN16931ExtendedUBLSerializer().serialize(invoice)

    _schema(root_name).assertValid(etree.fromstring(xml))
    parsed = _Parser().parse(xml)
    for field in (
        "preceding_invoice_uuid",
        "preceding_invoice_status_code",
        "delivery",
        "delivery_date",
        "attachments",
        "allowances_charges",
    ):
        assert getattr(parsed, field) == getattr(invoice, field), field
    line = parsed.line_items[0]
    assert (line.origin_country_code, line.period_start, line.period_end) == (
        "IN",
        invoice.line_items[0].period_start,
        invoice.line_items[0].period_end,
    )
    assert EN16931ExtendedUBLSerializer().serialize(parsed) == xml


def test_delivery_is_written_without_a_delivery_date() -> None:
    data = _data()
    del data["delivery_date"]
    data["delivery"] = {"address": {"country_code": "AU"}}
    xml = EN16931ExtendedUBLSerializer().serialize(EN16931PintInvoice.model_validate(data))

    _schema("Invoice").assertValid(etree.fromstring(xml))
    assert _Parser().parse(xml).delivery.address.country_code == "AU"


def test_an_empty_delivery_adds_nothing() -> None:
    data = _data()
    del data["delivery_date"]
    data["delivery"] = {}
    xml = EN16931ExtendedUBLSerializer().serialize(EN16931PintInvoice.model_validate(data))

    assert etree.fromstring(xml).find("cac:Delivery", _NS) is None


def test_the_extended_invoice_does_not_read_the_pint_fields() -> None:
    xml = EN16931ExtendedUBLSerializer().serialize(EN16931PintInvoice.model_validate(_data()))
    parsed = EN16931ExtendedUBLParser().parse(xml)

    assert type(parsed) is EN16931ExtendedInvoice
    assert not hasattr(parsed, "delivery")
    assert not hasattr(parsed.line_items[0], "origin_country_code")


def test_a_parser_without_the_opt_in_does_not_read_them() -> None:
    class Parser(EN16931ExtendedUBLParser):
        _invoice_model = EN16931PintInvoice

    xml = EN16931ExtendedUBLSerializer().serialize(EN16931PintInvoice.model_validate(_data()))
    parsed = Parser().parse(xml)

    assert parsed.delivery is None
    assert parsed.preceding_invoice_uuid is None
    assert parsed.line_items[0].origin_country_code is None
    assert parsed.attachments[0].uuid is None


def test_parent_line_instances_are_still_accepted() -> None:
    data = _data()
    extended = EN16931ExtendedInvoice.model_validate(data)
    data.update(
        line_items=extended.line_items,
        allowances_charges=extended.allowances_charges,
        attachments=extended.attachments,
    )
    assert EN16931PintInvoice.model_validate(data).line_items[0].line_id == "1"


@pytest.mark.parametrize(
    "change",
    [
        {"preceding_invoice_reference": None},
        {"delivery": {"shipment_delivery_date": "2026-01-01"}},
        {"delivery": {"address": {"city": "d"}}},
    ],
)
def test_incomplete_values_are_refused(change: dict) -> None:
    with pytest.raises(ValueError):
        EN16931PintInvoice.model_validate(_data() | change)


def test_a_subclass_can_add_item_and_line_elements() -> None:
    class Serializer(EN16931ExtendedUBLSerializer):
        def _complete_line(self, element, line, invoice) -> None:
            super()._complete_line(element, line, invoice)
            tag = f"{{{_NS['cac']}}}AdditionalItemIdentification"
            identification = etree.Element(tag)
            etree.SubElement(identification, f"{{{_NS['cbc']}}}ID", schemeName="CC").text = "0"
            self._add_to_item(element, identification)

    class Parser(_Parser):
        def _read_pint_invoice(self, data, root) -> None:
            super()._read_pint_invoice(data, root)
            data["note"] = "from the subclass"

    xml = Serializer().serialize(EN16931PintInvoice.model_validate(_data()))

    _schema("Invoice").assertValid(etree.fromstring(xml))
    assert Parser().parse(xml).note == "from the subclass"
