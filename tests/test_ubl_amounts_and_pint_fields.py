"""Decimals per amount type, credit note type codes, VAT rates and the PINT fields."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

from mcp_einvoicing_core.en16931 import (
    EN16931ExtendedInvoice,
    EN16931ExtendedParty,
    EN16931Party,
    EN16931PintInvoice,
)
from mcp_einvoicing_core.exceptions import DocumentGenerationError
from mcp_einvoicing_core.input_check import find_unknown_fields
from mcp_einvoicing_core.models import TaxIdentifier
from mcp_einvoicing_core.wire_formats import (
    EN16931ExtendedUBLParser,
    EN16931ExtendedUBLSerializer,
)

_XSD = Path(__file__).parent / "fixtures" / "ubl-2.1" / "maindoc"
_NS = {
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}


class _Precise(EN16931ExtendedUBLSerializer):
    _emit_item_price_extension = True
    _credit_note_type_codes = frozenset({"381", "261"})
    _line_amount_decimals = 3
    _categories_without_rate = frozenset({"O", "E"})
    _allowance_categories_without_rate = frozenset({"O", "E"})


def _party(name: str, **extra) -> dict:
    return {
        "name": name,
        "vat_id": "OM1234567890",
        "address": {
            "line_one": "Way 1",
            "line_two": "Block 2",
            "line_three": "Office 3",
            "city": "Muscat",
            "postcode": "100",
            "region": "Muscat",
            "country_subentity_code": "MO",
            "country_code": "OM",
        },
        "identifiers": [
            {"id": "12345678", "scheme_name": "CR"},
            {"id": "5412345000013", "scheme_id": "0088"},
        ],
        **extra,
    }


def _allowance(category: str, rate: str) -> dict:
    return {
        "is_charge": False,
        "amount": Decimal("0.125"),
        "base_amount": Decimal("1.250"),
        "tax_category": category,
        "tax_rate": Decimal(rate),
    }


def _invoice(**extra) -> EN16931PintInvoice:
    data = {
        "profile": "urn:peppol:pint:billing-1@om-1",
        "invoice_number": "OM-1",
        "invoice_date": date(2026, 12, 1),
        "currency_code": "OMR",
        "invoice_type_code_name": "10000000000000000000",
        "seller": _party("Seller"),
        "buyer": _party("Buyer"),
        "sum_of_line_net_amounts": Decimal("0.05"),
        "tax_exclusive_amount": Decimal("0.05"),
        "tax_total": Decimal("0"),
        "tax_inclusive_amount": Decimal("0.05"),
        "amount_due": Decimal("0.05"),
        "allowances_charges": [_allowance("E", "0")],
        "tax_lines": [
            {"category": "E", "rate": 0, "taxable_amount": Decimal("0.05"), "tax_amount": 0}
        ],
        "line_items": [
            {
                "line_id": "1",
                "name": "Item",
                "quantity": 1,
                "unit_code": "H87",
                "unit_price": Decimal("0.047"),
                "line_net_amount": Decimal("0.047"),
                "tax_category": "E",
                "tax_rate": 0,
                "line_allowances": [_allowance("E", "0")],
            }
        ],
        **extra,
    }
    return EN16931PintInvoice.model_validate(data)


def _foreign(**extra) -> EN16931PintInvoice:
    return _invoice(
        currency_code="USD",
        vat_accounting_currency_code="OMR",
        tax_total_in_accounting_currency=Decimal("0"),
        exchange_rate=Decimal("0.3845001"),
        **extra,
    )


class _Parser(EN16931ExtendedUBLParser):
    _invoice_model = EN16931PintInvoice


def _root(xml: bytes) -> etree._Element:
    root = etree.fromstring(xml)
    schema = etree.XMLSchema(etree.parse(str(_XSD / f"UBL-{etree.QName(root).localname}-2.1.xsd")))
    schema.assertValid(root)
    return root


def _texts(root: etree._Element, path: str) -> list[str]:
    return [element.text for element in root.findall(path, _NS)]


@pytest.mark.parametrize("type_code", ["380", "381", "261"])
def test_output_follows_the_ubl_schema(type_code: str) -> None:
    root = _root(_Precise().serialize(_foreign(invoice_type_code=type_code)))
    assert etree.QName(root).localname == ("Invoice" if type_code == "380" else "CreditNote")
    tag = "cbc:InvoiceTypeCode" if type_code == "380" else "cbc:CreditNoteTypeCode"
    type_element = root.find(tag, _NS)
    assert type_element is not None
    assert (type_element.text, type_element.get("name")) == (type_code, "10000000000000000000")


def test_type_261_keeps_the_invoice_root_by_default() -> None:
    xml = EN16931ExtendedUBLSerializer().serialize(_invoice(invoice_type_code="261"))
    assert etree.QName(etree.fromstring(xml)).localname == "Invoice"


def test_line_amounts_take_three_decimals_and_totals_two() -> None:
    root = _root(_Precise().serialize(_invoice()))
    line = "cac:InvoiceLine"
    assert _texts(root, f"{line}/cbc:LineExtensionAmount") == ["0.047"]
    assert _texts(root, f"{line}/cac:AllowanceCharge/cbc:Amount") == ["0.125"]
    assert _texts(root, f"{line}/cac:AllowanceCharge/cbc:BaseAmount") == ["1.250"]
    assert _texts(root, f"{line}/cac:ItemPriceExtension/cbc:Amount") == ["0.047"]
    assert _texts(root, f"{line}/cac:ItemPriceExtension/cac:TaxTotal/cbc:TaxAmount") == ["0.000"]
    # Document level allowances and totals have their own settings, both 2 here.
    assert _texts(root, "cac:AllowanceCharge/cbc:Amount") == ["0.13"]
    assert _texts(root, "cac:LegalMonetaryTotal/cbc:PayableAmount") == ["0.05"]
    assert _texts(root, "cac:TaxTotal/cac:TaxSubtotal/cbc:TaxableAmount") == ["0.05"]


def test_amount_decimals_are_set_per_amount_type() -> None:
    class Serializer(EN16931ExtendedUBLSerializer):
        _allowance_amount_decimals = 3
        _total_amount_decimals = 4

    root = etree.fromstring(Serializer().serialize(_invoice()))
    assert _texts(root, "cac:InvoiceLine/cbc:LineExtensionAmount") == ["0.05"]
    assert _texts(root, "cac:AllowanceCharge/cbc:Amount") == ["0.125"]
    assert _texts(root, "cac:TaxTotal/cbc:TaxAmount") == ["0.0000"]
    assert _texts(root, "cac:LegalMonetaryTotal/cbc:PayableAmount") == ["0.0500"]


def test_exempt_has_a_zero_rate_by_default() -> None:
    root = _root(EN16931ExtendedUBLSerializer().serialize(_invoice()))
    assert len(root.findall(".//cbc:Percent", _NS)) == 4


def test_exempt_without_a_rate_everywhere() -> None:
    root = _root(_Precise().serialize(_invoice()))
    assert root.findall(".//cbc:Percent", _NS) == []


def test_exempt_without_a_rate_on_lines_and_breakdown_only() -> None:
    class Serializer(EN16931ExtendedUBLSerializer):
        _categories_without_rate = frozenset({"O", "E"})

    root = _root(Serializer().serialize(_invoice()))
    assert _texts(root, "cac:AllowanceCharge/cac:TaxCategory/cbc:Percent") == ["0.00"]
    assert _texts(root, "cac:TaxTotal/cac:TaxSubtotal/cac:TaxCategory/cbc:Percent") == []
    assert _texts(root, "cac:InvoiceLine/cac:Item/cac:ClassifiedTaxCategory/cbc:Percent") == []


def test_party_and_address_fields_are_written() -> None:
    root = _root(_Precise().serialize(_invoice()))
    for wrapper in ("AccountingSupplierParty", "AccountingCustomerParty"):
        party = f"cac:{wrapper}/cac:Party"
        identifiers = root.findall(f"{party}/cac:PartyIdentification/cbc:ID", _NS)
        assert [(i.text, i.get("schemeName"), i.get("schemeID")) for i in identifiers] == [
            ("12345678", "CR", None),
            ("5412345000013", None, "0088"),
        ]
        address = f"{party}/cac:PostalAddress"
        assert _texts(root, f"{address}/cbc:CountrySubentityCode") == ["MO"]
        assert _texts(root, f"{address}/cac:AddressLine/cbc:Line") == ["Office 3"]


def test_creditor_identifier_follows_the_party_identifiers() -> None:
    invoice = _invoice(payment_means={"type_code": "59", "creditor_id": "OM98ZZZ1"})
    root = _root(_Precise().serialize(invoice))
    values = _texts(root, "cac:AccountingSupplierParty/cac:Party/cac:PartyIdentification/cbc:ID")
    assert values == ["12345678", "5412345000013", "OM98ZZZ1"]
    parsed = _Parser().parse(_Precise().serialize(invoice))
    assert isinstance(parsed.seller, EN16931ExtendedParty)
    assert [i.id for i in parsed.seller.identifiers] == ["12345678", "5412345000013"]
    assert parsed.payment_means is not None
    assert parsed.payment_means.creditor_id == "OM98ZZZ1"


@pytest.mark.parametrize("type_code", ["380", "261"])
def test_exchange_rate_is_written_unrounded(type_code: str) -> None:
    root = _root(_Precise().serialize(_foreign(invoice_type_code=type_code)))
    rate = "cac:TaxExchangeRate"
    assert _texts(root, f"{rate}/cbc:SourceCurrencyCode") == ["USD"]
    assert _texts(root, f"{rate}/cbc:TargetCurrencyCode") == ["OMR"]
    assert _texts(root, f"{rate}/cbc:CalculationRate") == ["0.3845001"]


def test_exchange_rate_needs_the_accounting_currency() -> None:
    with pytest.raises(DocumentGenerationError, match="vat_accounting_currency_code"):
        _Precise().serialize(_invoice(exchange_rate=Decimal("2")))


@pytest.mark.parametrize("type_code", ["380", "261"])
def test_parse_and_build_again_gives_the_same_document(type_code: str) -> None:
    first = _Precise().serialize(_foreign(invoice_type_code=type_code))
    parsed = _Parser().parse(first)
    assert isinstance(parsed, EN16931PintInvoice)
    assert parsed.invoice_type_code_name == "10000000000000000000"
    assert parsed.exchange_rate == Decimal("0.3845001")
    assert parsed.line_items[0].line_net_amount == Decimal("0.047")
    # The rate of an exempt line is not in the document and reads as 0.
    assert _Precise().serialize(parsed) == first
    again = EN16931PintInvoice.model_validate(parsed.model_dump())
    assert _Precise().serialize(again) == first


def test_zero_prepaid_amount_is_written_unless_omitted() -> None:
    class Serializer(EN16931ExtendedUBLSerializer):
        _omit_zero_prepaid_amount = True

    path = "cac:LegalMonetaryTotal/cbc:PrepaidAmount"
    default = _root(EN16931ExtendedUBLSerializer().serialize(_invoice()))
    assert _texts(default, path) == ["0.00"]
    assert _texts(_root(Serializer().serialize(_invoice())), path) == []
    prepaid = _invoice(prepaid_amount=Decimal("0.01"))
    assert _texts(_root(Serializer().serialize(prepaid)), path) == ["0.01"]


def test_the_document_uuid_is_read_back() -> None:
    uuid = "09f6d2c3-9432-5133-80fb-1cb251a6a089"
    xml = EN16931ExtendedUBLSerializer().serialize(_invoice(document_uuid=uuid))
    assert EN16931ExtendedUBLParser().parse(xml).document_uuid == uuid


def test_the_extended_invoice_keeps_its_fields() -> None:
    added = {"invoice_type_code_name", "exchange_rate"}
    assert not added & set(EN16931ExtendedInvoice.model_fields)
    assert EN16931ExtendedInvoice.model_fields["seller"].annotation is EN16931Party
    data = {"seller": _party("Seller"), "exchange_rate": 1}
    assert find_unknown_fields(EN16931PintInvoice, data) == []
    assert {f.path for f in find_unknown_fields(EN16931ExtendedInvoice, data)} >= {
        "exchange_rate",
        "seller.address.line_three",
    }


def test_the_extended_parser_returns_an_extended_invoice_by_default() -> None:
    parsed = EN16931ExtendedUBLParser().parse(_Precise().serialize(_invoice()))
    assert type(parsed) is EN16931ExtendedInvoice
    assert type(parsed.seller) is EN16931Party


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("OM1234567890", True),
        (" OM1234567890 ", True),
        ("1234567890", False),
        ("om1234567890", False),
        ("OM123456789", False),
        ("OM12345678901", False),
        ("OM123456789A", False),
    ],
)
def test_validate_om_vatin(value: str, valid: bool) -> None:
    assert TaxIdentifier.validate_om_vatin(value)[0] is valid
