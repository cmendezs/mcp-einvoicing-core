"""CII output against the UN/CEFACT D16B schema, and the positions the parser reads."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

from mcp_einvoicing_core.convert import Syntax, convert_wire_format
from mcp_einvoicing_core.en16931 import (
    EN16931Address,
    EN16931AllowanceCharge,
    EN16931Invoice,
    EN16931LineItem,
    EN16931Party,
    EN16931PaymentMeans,
    EN16931Tax,
)
from mcp_einvoicing_core.wire_formats import (
    CII_NSMAP,
    EN16931CIIParser,
    EN16931CIISerializer,
    EN16931UBLParser,
    EN16931UBLSerializer,
)

XSD = Path(__file__).parent / "fixtures" / "cii-d16b" / "CrossIndustryInvoice_100pD16B.xsd"
TXN = "/rsm:CrossIndustryInvoice/rsm:SupplyChainTradeTransaction"
AGREEMENT = f"{TXN}/ram:ApplicableHeaderTradeAgreement"
DELIVERY = f"{TXN}/ram:ApplicableHeaderTradeDelivery"
SETTLEMENT = f"{TXN}/ram:ApplicableHeaderTradeSettlement"
LINE = f"{TXN}/ram:IncludedSupplyChainTradeLineItem"


def party(name: str, **changes) -> EN16931Party:
    return EN16931Party(
        name=name,
        address=EN16931Address(
            line_one="Main 1", city="Berlin", postcode="10117", country_code="DE"
        ),
        **changes,
    )


def full_party(name: str) -> EN16931Party:
    return EN16931Party(
        name=name,
        address=EN16931Address(
            line_one="Main 1",
            line_two="Floor 2",
            city="Berlin",
            postcode="10117",
            country_code="DE",
            region="BE",
        ),
        vat_id="DE123456789",
        electronic_address="info@example.com",
        electronic_address_scheme="EM",
        contact_name="A. Person",
        contact_phone="+49 30 1",
        contact_email="a@example.com",
        legal_registration_id="123456789",
        legal_registration_id_scheme="0002",
        identifiers=[
            {"id": "4000001"},
            {"id": "C-1", "scheme_name": "CR"},
            {"id": "12345678900011", "scheme_id": "0009"},
        ],
    )


def adjustment(is_charge: bool, amount: str) -> EN16931AllowanceCharge:
    return EN16931AllowanceCharge(
        is_charge=is_charge,
        amount=amount,
        base_amount=100,
        percentage=amount,
        reason="Freight" if is_charge else "Discount",
        reason_code="FC" if is_charge else "95",
        tax_category="S",
        tax_rate=20,
    )


def minimal(category: str = "S", rate: str = "20", **changes) -> EN16931Invoice:
    vat = Decimal("0") if category == "O" else Decimal("20")
    return EN16931Invoice.model_validate(
        {
            "profile": "urn:cen.eu:en16931:2017",
            "invoice_number": "F1",
            "invoice_date": "2026-12-01",
            "seller": party("Seller", vat_id=None if category == "O" else "DE123456789"),
            "buyer": party("Buyer"),
            "sum_of_line_net_amounts": 100,
            "tax_exclusive_amount": 100,
            "tax_total": vat,
            "tax_inclusive_amount": 100 + vat,
            "amount_due": 100 + vat,
            "tax_lines": [
                EN16931Tax(category=category, rate=rate, taxable_amount=100, tax_amount=vat)
            ],
            "line_items": [
                EN16931LineItem(
                    line_id="1",
                    name="Item",
                    quantity=1,
                    unit_code="C62",
                    unit_price=100,
                    line_net_amount=100,
                    tax_category=category,
                    tax_rate=rate,
                )
            ],
            **changes,
        }
    )


def full(**changes) -> EN16931Invoice:
    line = EN16931LineItem(
        line_id="1",
        name="Item",
        description="Long description",
        quantity=10,
        unit_code="C62",
        unit_price="100",
        unit_price_base_quantity=10,
        line_net_amount=100,
        tax_category="S",
        tax_rate=20,
        buyer_accounting_reference="4711",
        seller_article_id="S-1",
        buyer_article_id="B-1",
        standard_article_id="04012345678901",
        standard_article_id_scheme="0160",
        line_allowances=[adjustment(False, "5"), adjustment(True, "5")],
    )
    return minimal(
        **{
            "business_process": "urn:example:process",
            "currency_code": "CZK",
            "vat_accounting_currency_code": "EUR",
            "tax_total_in_accounting_currency": "0.82",
            "buyer_reference": "B1",
            "purchase_order_reference": "PO1",
            "contract_reference": "C1",
            "project_reference": "P1",
            "note": "Note",
            "delivery_date": "2026-11-30",
            "billing_period_start": "2026-11-01",
            "billing_period_end": "2026-11-30",
            "seller": full_party("Seller"),
            "buyer": full_party("Buyer"),
            "allowances_total": 5,
            "charges_total": 5,
            "prepaid_amount": 10,
            "rounding_amount": "0.50",
            "amount_due": "110.50",
            "tax_lines": [
                EN16931Tax(
                    category="S",
                    rate=20,
                    taxable_amount=100,
                    tax_amount=20,
                    exemption_reason="Reason",
                    exemption_reason_code="VATEX-EU-O",
                )
            ],
            "allowances_charges": [adjustment(False, "5"), adjustment(True, "5")],
            "payment_means": EN16931PaymentMeans(
                type_code="59",
                iban="DE02120300000000202051",
                bic="BYLADEM1001",
                account_name="Seller",
                payment_id="F1",
                mandate_reference="M1",
                creditor_id="DE98ZZZ09999999999",
                debited_account_id="DE75512108001245126199",
            ),
            "payment_terms": "30 days",
            "due_date": "2026-12-31",
            "line_items": [line],
            "preceding_invoice_reference": "F0",
            "preceding_invoice_date": "2026-10-01",
            **changes,
        }
    )


CASES = {
    "minimal": minimal(),
    "full": full(),
    "credit note": full(invoice_type_code="381"),
    "category O": minimal(category="O", rate="0"),
}


def find(xml: bytes, path: str) -> list[str]:
    return [node.text for node in etree.fromstring(xml).xpath(path, namespaces=CII_NSMAP)]


def children(xml: bytes, path: str) -> list[str]:
    parent = etree.fromstring(xml).xpath(path, namespaces=CII_NSMAP)[0]
    return [etree.QName(child).localname for child in parent]


@pytest.fixture(scope="module")
def schema() -> etree.XMLSchema:
    return etree.XMLSchema(etree.parse(str(XSD)))


@pytest.mark.parametrize("name", CASES)
def test_output_follows_the_schema(name, schema):
    schema.validate(etree.fromstring(EN16931CIISerializer().serialize(CASES[name])))
    assert [error.message for error in schema.error_log] == []


@pytest.mark.parametrize("name", CASES)
def test_round_trip_keeps_every_field(name):
    xml = EN16931CIISerializer().serialize(CASES[name])
    assert EN16931CIIParser().parse(xml) == CASES[name]


@pytest.mark.parametrize("name", CASES)
def test_conversion_through_cii_keeps_every_value(name):
    ubl = EN16931UBLSerializer().serialize(CASES[name])
    back = convert_wire_format(convert_wire_format(ubl, target=Syntax.CII), target=Syntax.UBL)
    assert EN16931UBLParser().parse(back) == EN16931UBLParser().parse(ubl)


# Positions the schema alone does not explain


def test_references_and_period_are_in_the_settlement():
    xml = EN16931CIISerializer().serialize(full())
    tags = children(xml, SETTLEMENT)
    assert tags[tags.index("ApplicableTradeTax") + 1] == "BillingSpecifiedPeriod"
    assert tags[-1] == "InvoiceReferencedDocument"
    assert "InvoiceReferencedDocument" not in children(xml, AGREEMENT)
    assert children(xml, DELIVERY) == ["ActualDeliverySupplyChainEvent"]


def test_project_has_the_name_the_schema_requires():
    xml = EN16931CIISerializer().serialize(full())
    assert find(xml, f"{AGREEMENT}/ram:SpecifiedProcuringProject/ram:Name") == ["Project reference"]


def test_only_the_vat_total_states_its_currency():
    """Rule CII-DT-031."""
    root = etree.fromstring(EN16931CIISerializer().serialize(full()))
    amounts = root.xpath("//*[@currencyID]")
    assert [etree.QName(amount).localname for amount in amounts] == ["TaxTotalAmount"] * 2
    assert [amount.get("currencyID") for amount in amounts] == ["CZK", "EUR"]


# Reading


def test_indicator_written_as_a_number_is_read():
    xml = EN16931CIISerializer().serialize(full())
    xml = xml.replace(b"<udt:Indicator>true<", b"<udt:Indicator>1<")
    parsed = EN16931CIIParser().parse(xml)
    assert [ac.is_charge for ac in parsed.allowances_charges] == [False, True]


def as_written_before_1_42_3(xml: bytes) -> bytes:
    """Move the elements to the places where core wrote them until 1.42.2."""
    root = etree.fromstring(xml)

    def one(path: str) -> etree._Element:
        return root.xpath(path, namespaces=CII_NSMAP)[0]

    one(AGREEMENT).append(one(f"{SETTLEMENT}/ram:InvoiceReferencedDocument"))
    period = one(f"{SETTLEMENT}/ram:BillingSpecifiedPeriod")
    period.tag = f"{{{CII_NSMAP['ram']}}}DeliverySpecifiedPeriod"
    one(DELIVERY).append(period)
    for path in ("//ram:ChargeIndicator", "//ram:ReceivableSpecifiedTradeAccountingAccount"):
        for element in root.xpath(path, namespaces=CII_NSMAP):
            text = element[0].text
            element.remove(element[0])
            element.text = text
    return etree.tostring(root)


def test_documents_from_earlier_versions_are_still_read():
    old = as_written_before_1_42_3(EN16931CIISerializer().serialize(full()))
    assert EN16931CIIParser().parse(old) == full()


def test_the_schema_position_wins_over_the_earlier_one():
    xml = EN16931CIISerializer().serialize(full())
    root = etree.fromstring(xml)
    earlier = etree.fromstring(as_written_before_1_42_3(xml).replace(b">F0<", b">OLD<"))
    path = f"{AGREEMENT}/ram:InvoiceReferencedDocument"
    root.xpath(AGREEMENT, namespaces=CII_NSMAP)[0].append(
        earlier.xpath(path, namespaces=CII_NSMAP)[0]
    )
    assert EN16931CIIParser().parse(etree.tostring(root)).preceding_invoice_reference == "F0"
