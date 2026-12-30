"""Values that the EN 16931 serializers and parsers once rounded, misplaced or invented."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from decimal import Decimal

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
from mcp_einvoicing_core.exceptions import DocumentGenerationError
from mcp_einvoicing_core.wire_formats import (
    CII_NSMAP,
    UBL_NSMAP,
    EN16931CIIParser,
    EN16931CIISerializer,
    EN16931UBLParser,
    EN16931UBLSerializer,
)

UBL = (EN16931UBLSerializer, EN16931UBLParser)
CII = (EN16931CIISerializer, EN16931CIIParser)
BOTH = pytest.mark.parametrize(("serializer", "parser"), [UBL, CII], ids=["ubl", "cii"])
PRICE = {
    EN16931UBLSerializer: "//cbc:PriceAmount",
    EN16931CIISerializer: "//ram:ChargeAmount",
}
PERCENT = {
    EN16931UBLSerializer: "//cbc:Percent",
    EN16931CIISerializer: "//ram:RateApplicablePercent",
}
SAXON = importlib.util.find_spec("saxonche") is not None


def invoice(line: dict | None = None, category: str = "S", rate: str = "20", **changes):
    party = {
        "address": EN16931Address(
            line_one="Main 1", city="Bratislava", postcode="81101", country_code="SK"
        ),
        "electronic_address_scheme": "0245",
    }
    vat = Decimal("0") if category == "O" else Decimal("20")
    vat_ids = (None, None) if category == "O" else ("SK2020000001", "SK2020000012")
    return EN16931Invoice.model_validate(
        {
            "profile": "urn:cen.eu:en16931:2017",
            "invoice_number": "F1",
            "invoice_date": "2026-12-01",
            "buyer_reference": "B1",
            "payment_terms": "30 days",
            "seller": EN16931Party(
                name="Seller", vat_id=vat_ids[0], electronic_address="2020000001", **party
            ),
            "buyer": EN16931Party(
                name="Buyer", vat_id=vat_ids[1], electronic_address="2020000012", **party
            ),
            "sum_of_line_net_amounts": 100,
            "tax_exclusive_amount": 100,
            "tax_total": vat,
            "tax_inclusive_amount": 100 + vat,
            "amount_due": 100 + vat,
            "tax_lines": [
                EN16931Tax(
                    category=category,
                    rate=rate,
                    taxable_amount=100,
                    tax_amount=vat,
                    exemption_reason="Not subject to VAT" if category == "O" else None,
                )
            ],
            "line_items": [
                EN16931LineItem(
                    **{
                        "line_id": "1",
                        "name": "Item",
                        "quantity": 1,
                        "unit_code": "C62",
                        "unit_price": 100,
                        "line_net_amount": 100,
                        "tax_category": category,
                        "tax_rate": rate,
                        **(line or {}),
                    }
                )
            ],
            **changes,
        }
    )


def find(xml: bytes, path: str) -> list[str]:
    nodes = etree.fromstring(xml).xpath(path, namespaces={**UBL_NSMAP, **CII_NSMAP})
    return [node.text for node in nodes]


def children(xml: bytes, path: str = "/*") -> list[str]:
    nodes = etree.fromstring(xml).xpath(path, namespaces={**UBL_NSMAP, **CII_NSMAP})
    return [etree.QName(child).localname for child in nodes[0]]


# Rounding


@BOTH
@pytest.mark.parametrize(
    ("price", "written"),
    [
        ("0.0125", "0.0125"),
        ("1.2345678912", "1.2345678912"),
        ("10", "10.00"),
        ("10.5000", "10.50"),
        ("1E+3", "1000.00"),
    ],
)
def test_unit_price_is_written_in_full(serializer, parser, price, written):
    xml = serializer().serialize(invoice({"unit_price": Decimal(price), "quantity": 8000}))
    assert find(xml, PRICE[serializer]) == [written]
    assert parser().parse(xml).line_items[0].unit_price == Decimal(price)


@BOTH
def test_percentages_are_written_in_full(serializer, parser):
    allowance = EN16931AllowanceCharge(
        is_charge=False,
        amount=5,
        base_amount=100,
        percentage="5.125",
        reason="Discount",
        tax_category="S",
        tax_rate="5.125",
    )
    source = invoice(rate="5.125", allowances_charges=[allowance])
    parsed = parser().parse(serializer().serialize(source))
    assert parsed.tax_lines[0].rate == Decimal("5.125")
    assert parsed.line_items[0].tax_rate == Decimal("5.125")
    assert parsed.allowances_charges[0].percentage == Decimal("5.125")
    assert parsed.allowances_charges[0].tax_rate == Decimal("5.125")


@BOTH
def test_quantities_never_use_an_exponent(serializer, parser):
    line = {"quantity": Decimal("1E+3"), "unit_price_base_quantity": Decimal("1E+2")}
    xml = serializer().serialize(invoice(line))
    assert b"E+" not in xml
    assert parser().parse(xml).line_items[0].quantity == 1000


@BOTH
def test_a_country_can_set_its_own_price_format(serializer, parser):
    class FourDecimals(serializer):
        def _format_unit_price(self, value):
            return f"{value:.4f}"

    xml = FourDecimals().serialize(invoice({"unit_price": Decimal("1.5")}))
    assert find(xml, PRICE[serializer]) == ["1.5000"]


@BOTH
def test_amounts_keep_two_decimals(serializer, parser):
    xml = serializer().serialize(invoice({"line_net_amount": Decimal("100.005")}))
    assert parser().parse(xml).line_items[0].line_net_amount == Decimal("100.01")


# Credit note and project reference


def test_credit_note_has_no_top_level_due_date():
    xml = EN16931UBLSerializer().serialize(invoice(invoice_type_code="381", due_date="2026-12-31"))
    assert "DueDate" not in children(xml)
    assert find(xml, "/*/cac:PaymentMeans/cbc:PaymentDueDate") == ["2026-12-31"]
    assert str(EN16931UBLParser().parse(xml).due_date) == "2026-12-31"


def test_credit_note_written_as_invoice_keeps_its_due_date():
    class AsInvoice(EN16931UBLSerializer):
        _credit_note_as_invoice = True

    xml = AsInvoice().serialize(
        invoice(invoice_type_code="381", due_date="2026-12-31", project_reference="P1")
    )
    assert find(xml, "/*/cbc:DueDate") == ["2026-12-31"]
    assert find(xml, "/*/cac:ProjectReference/cbc:ID") == ["P1"]


def test_project_reference_on_an_invoice():
    xml = EN16931UBLSerializer().serialize(invoice(project_reference="P1"))
    assert find(xml, "/*/cac:ProjectReference/cbc:ID") == ["P1"]
    assert "AdditionalDocumentReference" not in children(xml)
    assert EN16931UBLParser().parse(xml).project_reference == "P1"


def test_project_reference_on_a_credit_note():
    xml = EN16931UBLSerializer().serialize(invoice(invoice_type_code="381", project_reference="P1"))
    reference = "/*/cac:AdditionalDocumentReference"
    assert children(xml, reference) == ["ID", "DocumentTypeCode"]
    assert find(xml, f"{reference}/cbc:DocumentTypeCode") == ["50"]
    assert "ProjectReference" not in children(xml)
    assert EN16931UBLParser().parse(xml).project_reference == "P1"


def test_a_supporting_document_is_not_a_project():
    xml = (
        EN16931UBLSerializer()
        .serialize(invoice())
        .replace(
            b"<cac:AccountingSupplierParty>",
            b"<cac:AdditionalDocumentReference><cbc:ID>timesheet.pdf</cbc:ID>"
            b"</cac:AdditionalDocumentReference><cac:AccountingSupplierParty>",
        )
    )
    assert EN16931UBLParser().parse(xml).project_reference is None


# VAT category O


@BOTH
def test_not_subject_to_vat_has_no_rate(serializer, parser):
    allowance = EN16931AllowanceCharge(
        is_charge=False, amount=1, reason="Discount", tax_category="O", tax_rate=0
    )
    source = invoice(
        {"line_allowances": [allowance]}, category="O", rate="0", allowances_charges=[allowance]
    )
    xml = serializer().serialize(source)
    assert find(xml, PERCENT[serializer]) == []
    assert parser().parse(xml).tax_lines[0].rate == 0


@BOTH
def test_other_categories_keep_their_rate(serializer, parser):
    xml = serializer().serialize(invoice(category="Z", rate="0"))
    assert set(find(xml, PERCENT[serializer])) == {"0.00"}


# Accounting currency


@BOTH
def test_vat_total_in_the_accounting_currency(serializer, parser):
    xml = serializer().serialize(
        invoice(
            currency_code="CZK",
            vat_accounting_currency_code="eur",
            tax_total_in_accounting_currency="0.82",
        )
    )
    parsed = parser().parse(xml)
    assert parsed.currency_code == "CZK"
    assert parsed.tax_total == 20
    assert parsed.vat_accounting_currency_code == "EUR"
    assert parsed.tax_total_in_accounting_currency == Decimal("0.82")
    assert len(parsed.tax_lines) == 1


def test_accounting_currency_position_in_ubl():
    xml = EN16931UBLSerializer().serialize(
        invoice(
            currency_code="CZK",
            vat_accounting_currency_code="EUR",
            tax_total_in_accounting_currency="0.82",
        )
    )
    tags = children(xml)
    assert tags[tags.index("DocumentCurrencyCode") + 1] == "TaxCurrencyCode"
    assert tags.count("TaxTotal") == 2
    assert find(xml, "/*/cac:TaxTotal[not(cac:TaxSubtotal)]/cbc:TaxAmount/@currencyID/..") == [
        "0.82"
    ]


def test_accounting_total_listed_first_is_not_taken_as_the_vat_total():
    xml = EN16931UBLSerializer().serialize(
        invoice(
            currency_code="CZK",
            vat_accounting_currency_code="EUR",
            tax_total_in_accounting_currency="0.82",
        )
    )
    root = etree.fromstring(xml)
    first, second = root.findall("cac:TaxTotal", UBL_NSMAP)
    first.addprevious(second)
    parsed = EN16931UBLParser().parse(etree.tostring(root))
    assert (parsed.tax_total, parsed.tax_total_in_accounting_currency) == (20, Decimal("0.82"))


@BOTH
def test_accounting_total_needs_its_currency(serializer, parser):
    with pytest.raises(DocumentGenerationError, match="vat_accounting_currency_code"):
        serializer().serialize(invoice(tax_total_in_accounting_currency="0.82"))


# Direct debit


@BOTH
def test_direct_debit_round_trip(serializer, parser):
    means = EN16931PaymentMeans(
        type_code="59",
        mandate_reference="M1",
        creditor_id="SK00ZZZ70000000001",
        debited_account_id="SK3112000000198742637541",
    )
    xml = serializer().serialize(invoice(payment_means=means))
    assert parser().parse(xml).payment_means == means


def test_creditor_id_is_a_sepa_seller_identifier():
    means = EN16931PaymentMeans(type_code="59", mandate_reference="M1", creditor_id="C1")
    xml = EN16931UBLSerializer().serialize(invoice(payment_means=means))
    seller = "/*/cac:AccountingSupplierParty/cac:Party"
    assert find(xml, f"{seller}/cac:PartyIdentification/cbc:ID[@schemeID='SEPA']") == ["C1"]
    assert children(xml, seller)[:3] == ["EndpointID", "PartyIdentification", "PostalAddress"]
    assert find(xml, "//cac:PayerFinancialAccount") == []


def test_creditor_id_of_a_payee_is_read():
    means = EN16931PaymentMeans(type_code="59", mandate_reference="M1")
    xml = (
        EN16931UBLSerializer()
        .serialize(invoice(payment_means=means))
        .replace(
            b"<cac:PaymentMeans>",
            b"<cac:PayeeParty><cac:PartyIdentification><cbc:ID schemeID='SEPA'>C2</cbc:ID>"
            b"</cac:PartyIdentification></cac:PayeeParty><cac:PaymentMeans>",
        )
    )
    assert EN16931UBLParser().parse(xml).payment_means.creditor_id == "C2"


# Parsers


def test_ubl_company_number_is_not_a_vat_number():
    xml = (
        EN16931UBLSerializer()
        .serialize(invoice(category="O", rate="0"))
        .replace(
            b"</cbc:RegistrationName>", b"</cbc:RegistrationName><cbc:CompanyID>123</cbc:CompanyID>"
        )
    )
    assert EN16931UBLParser().parse(xml).seller.vat_id is None


def test_ubl_vat_number_is_found_after_another_tax_registration():
    xml = (
        EN16931UBLSerializer()
        .serialize(invoice())
        .replace(
            b"<cac:PartyTaxScheme>",
            b"<cac:PartyTaxScheme><cbc:CompanyID>999</cbc:CompanyID><cac:TaxScheme>"
            b"<cbc:ID>TAX</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme><cac:PartyTaxScheme>",
        )
    )
    assert EN16931UBLParser().parse(xml).seller.vat_id == "SK2020000001"


def test_cii_tax_number_is_not_a_vat_number():
    xml = (
        EN16931CIISerializer()
        .serialize(invoice())
        .replace(
            b"<ram:SpecifiedTaxRegistration>",
            b"<ram:SpecifiedTaxRegistration><ram:ID schemeID='FC'>999</ram:ID>"
            b"</ram:SpecifiedTaxRegistration><ram:SpecifiedTaxRegistration>",
        )
    )
    assert EN16931CIIParser().parse(xml).seller.vat_id == "SK2020000001"


@BOTH
def test_missing_issue_date_is_an_error(serializer, parser):
    xml = serializer().serialize(invoice())
    for element in (
        b"<cbc:IssueDate>2026-12-01</cbc:IssueDate>",
        b'<udt:DateTimeString format="102">20261201</udt:DateTimeString>',
    ):
        xml = xml.replace(element, b"")
    with pytest.raises(ValueError, match="BT-2"):
        parser().parse(xml)


# EN 16931 rules and conversion

CASES = {
    "price": invoice({"unit_price": "0.0125", "quantity": 8000}),
    "category O": invoice(category="O", rate="0"),
    "credit note": invoice(invoice_type_code="381", due_date="2026-12-31", project_reference="P1"),
    "currency": invoice(
        currency_code="CZK",
        vat_accounting_currency_code="EUR",
        tax_total_in_accounting_currency="0.82",
    ),
    "direct debit": invoice(
        project_reference="P1",
        payment_means=EN16931PaymentMeans(
            type_code="59", mandate_reference="M1", creditor_id="C1", debited_account_id="A1"
        ),
    ),
}


@pytest.fixture(scope="module")
def rules():
    pytest.importorskip("saxonche")
    from mcp_einvoicing_core.schematron_artifacts import en16931_base_schematron_validator

    return en16931_base_schematron_validator()


class WithCompanyNumber(EN16931UBLSerializer):
    """BR-CO-26: a seller without a VAT number needs a registration number (BT-30)."""

    def _get_party_legal_entity_company_id(self, party):
        return ("12345678", None)


@pytest.mark.parametrize("name", CASES)
def test_output_passes_the_en16931_rules(name, rules):
    result = rules.validate(WithCompanyNumber().serialize(CASES[name]))
    assert [(e.rule_id, e.text) for e in result.errors] == []


@pytest.mark.parametrize("name", CASES)
def test_conversion_keeps_the_values(name):
    ubl = EN16931UBLSerializer().serialize(CASES[name])
    back = convert_wire_format(convert_wire_format(ubl, target=Syntax.CII), target=Syntax.UBL)
    assert EN16931UBLParser().parse(back) == EN16931UBLParser().parse(ubl)


# Saxon lifetime

SCRIPT = """
import gc, sys, threading
from mcp_einvoicing_core.schematron_artifacts import en16931_base_schematron_validator
kept = []
def work():
    kept.append(en16931_base_schematron_validator())
    kept[0].validate(b"<a/>")
thread = threading.Thread(target=work)
thread.start()
thread.join()
if sys.argv[1] == "drop":
    kept.clear()
    gc.collect()
print("finished")
"""


@pytest.mark.skipif(not SAXON, reason="saxonche is not installed")
@pytest.mark.parametrize("lifetime", ["keep", "drop"])
def test_a_validator_created_in_a_thread_does_not_crash_the_process(lifetime):
    run = subprocess.run(
        [sys.executable, "-c", SCRIPT, lifetime], capture_output=True, text=True, timeout=60
    )
    assert (run.returncode, run.stdout.strip()) == (0, "finished"), run.stderr[-500:]
