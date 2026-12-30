"""PEM signing, C14N 1.1, Saudi VAT check and the 381 Invoice-root opt-in."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from cryptography.x509.oid import NameOID
from lxml import etree

from mcp_einvoicing_core import (
    EN16931Address,
    EN16931Invoice,
    EN16931Party,
    EN16931Tax,
    canonicalize_c14n11,
    load_pem_signing_material,
    sign_data,
)
from mcp_einvoicing_core.models import TaxIdentifier
from mcp_einvoicing_core.wire_formats import EN16931UBLSerializer


def _pem(key: ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey) -> tuple[bytes, bytes]:
    """Generate a throwaway self-signed certificate for *key*."""
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(7)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return key_pem, cert.public_bytes(serialization.Encoding.PEM)


def test_ecdsa_secp256k1_round_trip_from_pem() -> None:
    key = ec.generate_private_key(ec.SECP256K1())
    material = load_pem_signing_material(*_pem(key))

    assert material.serial_number == 7
    assert material.certificate_sha256 == hashlib.sha256(material.certificate_der).digest()
    assert "private_key" not in repr(material)

    signature = sign_data(material.private_key, b"payload")
    key.public_key().verify(signature, b"payload", ec.ECDSA(hashes.SHA256()))

    digest = hashlib.sha256(b"payload").digest()
    signature = sign_data(material.private_key, digest, prehashed=True)
    key.public_key().verify(signature, b"payload", ec.ECDSA(hashes.SHA256()))
    key.public_key().verify(signature, digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))


def test_rsa_signature_still_pkcs1v15() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signature = sign_data(key, b"payload")
    key.public_key().verify(signature, b"payload", padding.PKCS1v15(), hashes.SHA256())


def test_key_must_match_certificate() -> None:
    key_pem, _ = _pem(ec.generate_private_key(ec.SECP256K1()))
    _, cert_pem = _pem(ec.generate_private_key(ec.SECP256K1()))
    with pytest.raises(ValueError, match="does not match"):
        load_pem_signing_material(key_pem, cert_pem)


def test_unsupported_key_type_is_rejected() -> None:
    with pytest.raises(TypeError):
        sign_data(object(), b"payload")


def test_c14n11_drops_declaration_and_comments() -> None:
    root = etree.fromstring(b'<?xml version="1.0"?><a b="2" a="1"><!-- c --><d/></a>')
    assert canonicalize_c14n11(root) == b'<a a="1" b="2"><d></d></a>'


def test_c14n11_refuses_inherited_xml_attributes() -> None:
    root = etree.fromstring(b'<a xml:id="x"><b/></a>')
    assert canonicalize_c14n11(root)
    with pytest.raises(ValueError):
        canonicalize_c14n11(root[0])


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("300000000000003", True),
        ("30000000000003", False),
        ("100000000000003", False),
        ("300000000000001", False),
        ("3000000000000A3", False),
    ],
)
def test_validate_sa_vat(value: str, valid: bool) -> None:
    assert TaxIdentifier.validate_sa_vat(value)[0] is valid


def test_credit_note_root_opt_in() -> None:
    class AsInvoice(EN16931UBLSerializer):
        _credit_note_as_invoice = True

    address = EN16931Address(
        line_one="1 Test St", city="Riyadh", postcode="12345", country_code="SA"
    )
    party = EN16931Party(name="Test", address=address)
    invoice = EN16931Invoice(
        profile="urn:test",
        invoice_number="CN-1",
        invoice_date=date(2027, 1, 2),
        invoice_type_code="381",
        seller=party,
        buyer=party,
        sum_of_line_net_amounts=Decimal("0"),
        tax_exclusive_amount=Decimal("0"),
        tax_total=Decimal("0"),
        tax_inclusive_amount=Decimal("0"),
        amount_due=Decimal("0"),
        tax_lines=[
            EN16931Tax(
                category="O",
                rate=Decimal("0"),
                taxable_amount=Decimal("0"),
                tax_amount=Decimal("0"),
            )
        ],
    )
    default = etree.fromstring(EN16931UBLSerializer().serialize(invoice))
    opted = etree.fromstring(AsInvoice().serialize(invoice))
    assert etree.QName(default).localname == "CreditNote"
    assert etree.QName(opted).localname == "Invoice"
    assert opted.findtext("{*}InvoiceTypeCode") == "381"
