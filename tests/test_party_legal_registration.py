"""The identifiers of a party (BT-29 / BT-46, BT-30 / BT-47) in UBL and CII."""

from pathlib import Path

import pytest
from lxml import etree

from mcp_einvoicing_core.en16931 import EN16931Address, EN16931Invoice, EN16931Party
from mcp_einvoicing_core.wire_formats import (
    EN16931CIIParser,
    EN16931CIISerializer,
    EN16931UBLParser,
    EN16931UBLSerializer,
)

_FIXTURES = Path(__file__).parent / "fixtures"
_NS = {
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
}
_UBL_PATH = ".//cac:PartyLegalEntity/cbc:CompanyID"
_CII_PATH = ".//ram:SpecifiedLegalOrganization/ram:ID"
_ADDRESS = EN16931Address(line_one="1 rue A", city="Paris", postcode="75001", country_code="FR")


def _invoice(**party) -> EN16931Invoice:
    return EN16931Invoice.model_validate(
        {
            "profile": "urn:cen.eu:en16931:2017",
            "invoice_number": "1",
            "invoice_date": "2026-12-01",
            "seller": {"name": "S", "address": _ADDRESS, "contact_name": "n", **party},
            "buyer": {"name": "B", "address": _ADDRESS, **party},
            "sum_of_line_net_amounts": 10,
            "tax_exclusive_amount": 10,
            "tax_total": 2,
            "tax_inclusive_amount": 12,
            "amount_due": 12,
            "tax_lines": [{"category": "S", "rate": 20, "taxable_amount": 10, "tax_amount": 2}],
            "line_items": [
                {
                    "line_id": "1",
                    "name": "I",
                    "quantity": 1,
                    "unit_code": "C62",
                    "unit_price": 10,
                    "line_net_amount": 10,
                    "tax_category": "S",
                    "tax_rate": 20,
                }
            ],
        }
    )


_WRITERS = [
    (EN16931UBLSerializer, EN16931UBLParser, _UBL_PATH),
    (EN16931CIISerializer, EN16931CIIParser, _CII_PATH),
]


@pytest.mark.parametrize(("writer", "parser", "path"), _WRITERS)
@pytest.mark.parametrize("scheme", ["0002", None])
def test_written_and_read_back(writer, parser, path, scheme) -> None:
    invoice = _invoice(legal_registration_id="123456789", legal_registration_id_scheme=scheme)
    xml = writer().serialize(invoice)
    found = etree.fromstring(xml).findall(path, _NS)
    assert [(e.text, e.get("schemeID")) for e in found] == [("123456789", scheme)] * 2
    parsed = parser().parse(xml)
    for party in (parsed.seller, parsed.buyer):
        assert party.legal_registration_id == "123456789"
        assert party.legal_registration_id_scheme == scheme
    assert writer().serialize(parsed) == xml


@pytest.mark.parametrize(("writer", "parser", "path"), _WRITERS)
def test_nothing_is_written_when_unset(writer, parser, path) -> None:
    xml = writer().serialize(_invoice())
    assert etree.fromstring(xml).findall(path, _NS) == []
    assert parser().parse(xml).seller.legal_registration_id is None


def test_ubl_with_the_identifier_follows_the_schema() -> None:
    invoice = _invoice(legal_registration_id="123456789", legal_registration_id_scheme="0002")
    schema = etree.XMLSchema(
        etree.parse(str(_FIXTURES / "ubl-2.1" / "maindoc" / "UBL-Invoice-2.1.xsd"))
    )
    schema.assertValid(etree.fromstring(EN16931UBLSerializer().serialize(invoice)))


class _HookSerializer(EN16931UBLSerializer):
    def _get_party_legal_entity_company_id(self, party: EN16931Party):
        return ("HOOK", "TL") if party.name == "S" else (party.legal_registration_id, None)


def test_a_serialiser_hook_keeps_precedence() -> None:
    invoice = _invoice(legal_registration_id="123456789", legal_registration_id_scheme="0002")
    root = etree.fromstring(_HookSerializer().serialize(invoice))
    found = root.findall(_UBL_PATH, _NS)
    assert [(e.text, e.get("schemeID"), e.get("schemeAgencyID")) for e in found] == [
        ("HOOK", None, "TL"),
        ("123456789", "0002", None),
    ]


def test_a_scheme_needs_an_identifier() -> None:
    with pytest.raises(ValueError, match="needs legal_registration_id"):
        EN16931Party(name="S", address=_ADDRESS, legal_registration_id_scheme="0002")


@pytest.mark.parametrize(("writer", "parser", "path"), _WRITERS)
def test_party_identifiers_are_written_and_read_back(writer, parser, path) -> None:
    invoice = _invoice(identifiers=[{"id": "12345678900011", "scheme_id": "0009"}, {"id": "C-1"}])
    xml = writer().serialize(invoice)
    parsed = parser().parse(xml)
    for party in (parsed.seller, parsed.buyer):
        assert {(i.id, i.scheme_id) for i in party.identifiers} == {
            ("12345678900011", "0009"),
            ("C-1", None),
        }
    assert writer().serialize(parsed) == xml


def test_cii_uses_global_id_only_with_a_scheme_and_writes_it_last() -> None:
    invoice = _invoice(identifiers=[{"id": "G", "scheme_id": "0009"}, {"id": "P"}])
    root = etree.fromstring(EN16931CIISerializer().serialize(invoice))
    seller = root.find(".//ram:SellerTradeParty", _NS)
    assert seller is not None
    assert [(etree.QName(c).localname, c.text) for c in seller][:2] == [
        ("ID", "P"),
        ("GlobalID", "G"),
    ]
