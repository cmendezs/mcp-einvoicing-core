"""Comments and processing instructions must not shorten a value that is read."""

from __future__ import annotations

import pytest
from lxml import etree

from mcp_einvoicing_core.en16931 import EN16931PaymentMeans
from mcp_einvoicing_core.wire_formats import (
    EN16931CIIParser,
    EN16931CIISerializer,
    EN16931UBLParser,
    EN16931UBLSerializer,
)
from mcp_einvoicing_core.xml_utils import safe_fromstring
from tests.test_wire_formats import _make_invoice


@pytest.mark.parametrize(
    "value",
    [
        b"182<!-- c -->.50",
        b"182<?x y?>.50",
        b"<!-- a -->18<?x?>2<!-- b -->.5<![CDATA[0]]><!-- c -->",
    ],
)
def test_value_is_read_in_full(value: bytes) -> None:
    root = safe_fromstring(b"<a><b>" + value + b"</b></a>")
    assert root[0].text == "182.50"


def test_root_value_is_read_in_full() -> None:
    assert safe_fromstring(b"<a>SK3112<!-- -->0000<?p?>0019</a>").text == "SK311200000019"


def test_processing_instruction_outside_a_value_is_kept() -> None:
    document = b'<?s href="x"?><a><?t u?><b>1</b></a>'
    root = safe_fromstring(document)
    assert etree.tostring(root.getroottree(), method="c14n") == (
        b'<?s href="x"?>\n<a><?t u?><b>1</b></a>'
    )


@pytest.mark.parametrize(
    ("serializer", "parser"),
    [(EN16931UBLSerializer, EN16931UBLParser), (EN16931CIISerializer, EN16931CIIParser)],
)
def test_parsers_read_full_amounts_and_iban(serializer: type, parser: type) -> None:
    invoice = _make_invoice(
        payment_means=EN16931PaymentMeans(type_code="30", iban="BE68539007547034")
    )
    xml = serializer().serialize(invoice)
    amount = str(invoice.amount_due).encode()
    assert amount in xml and b"BE68539007547034" in xml
    split = xml.replace(amount + b"<", amount[:2] + b"<!-- c -->" + amount[2:] + b"<")
    split = split.replace(b"BE68539007547034", b"BE68<?x y?>539007547034")

    parsed = parser().parse(split)

    assert parsed.amount_due == invoice.amount_due
    assert parsed.payment_means is not None
    assert parsed.payment_means.iban == "BE68539007547034"
