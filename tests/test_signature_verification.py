"""Signed output must verify: XML-DSig, XAdES and CAdES.

The XML checks do not reuse the signer's canonicalisation. ``_canonical`` below
is a separate, minimal Canonical XML 1.0 writer that works from the parsed,
signed document, so a fault shared by signing and ``verify()`` cannot hide.
"""

from __future__ import annotations

import base64
import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import Encoding
from lxml import etree

from mcp_einvoicing_core.digital_signature import (
    CAdESSigner,
    CAdESSignerConfig,
    XAdESEPESSigner,
    XAdESSignerConfig,
    XMLDSigSigner,
    XMLDSigSignerConfig,
    _load_pkcs12,
    canonicalize_c14n11,
)
from tests.test_digital_signature import _generate_test_p12

_DS = "http://www.w3.org/2000/09/xmldsig#"
_XML_NS = "http://www.w3.org/XML/1998/namespace"


@pytest.fixture()
def p12_path(tmp_path: Path) -> Path:
    path = tmp_path / "cert.p12"
    _generate_test_p12(path, password=b"test")
    return path


# ---------------------------------------------------------------------------
# Independent Canonical XML 1.0 (inclusive, without comments)
# ---------------------------------------------------------------------------


def _escape_text(value: str) -> str:
    for raw, escaped in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("\r", "&#xD;")):
        value = value.replace(raw, escaped)
    return value


def _escape_attribute(value: str) -> str:
    for raw, escaped in (
        ("&", "&amp;"),
        ("<", "&lt;"),
        ('"', "&quot;"),
        ("\t", "&#x9;"),
        ("\n", "&#xA;"),
        ("\r", "&#xD;"),
    ):
        value = value.replace(raw, escaped)
    return value


def _qualified(name: str, nsmap: dict[str | None, str]) -> tuple[str, str, str]:
    """Return ``(namespace, local name, prefixed name)`` of an attribute."""
    if not name.startswith("{"):
        return "", name, name
    uri, local = name[1:].split("}")
    prefix = "xml" if uri == _XML_NS else next(p for p, u in nsmap.items() if u == uri and p)
    return uri, local, f"{prefix}:{local}"


def _canonical(
    element: etree._Element,
    inherited: dict[str | None, str] | None = None,
    skip: etree._Element | None = None,
) -> str:
    apex = inherited is None
    inherited = inherited or {}
    nsmap = element.nsmap
    declarations = [(p or "", u) for p, u in nsmap.items() if inherited.get(p) != u]
    if inherited.get(None) and not nsmap.get(None):
        declarations.append(("", ""))
    attributes = dict(element.attrib)
    if apex:
        for ancestor in element.iterancestors():
            for name, value in ancestor.attrib.items():
                if name.startswith(f"{{{_XML_NS}}}"):
                    attributes.setdefault(name, value)
    local = etree.QName(element).localname
    tag = f"{element.prefix}:{local}" if element.prefix else local
    out = [f"<{tag}"]
    for prefix, uri in sorted(declarations):
        colon = ":" if prefix else ""
        out.append(f' xmlns{colon}{prefix}="{_escape_attribute(uri)}"')
    for _, _, name, value in sorted((*_qualified(n, nsmap), v) for n, v in attributes.items()):
        out.append(f' {name}="{_escape_attribute(value)}"')
    out.append(">")
    out.append(_escape_text(element.text or ""))
    for child in element:
        if child is not skip and isinstance(child.tag, str):
            out.append(_canonical(child, nsmap, skip))
        out.append(_escape_text(child.tail or ""))
    out.append(f"</{tag}>")
    return "".join(out)


def _assert_independently_valid(signed: bytes) -> None:
    """Check every Reference digest and the SignatureValue without core code."""
    root = etree.fromstring(signed)
    signature = root.find(f".//{{{_DS}}}Signature")
    signed_info = signature.find(f"{{{_DS}}}SignedInfo")
    for reference in signed_info.findall(f"{{{_DS}}}Reference"):
        uri = reference.get("URI")
        if uri:
            (target,) = root.xpath("//*[@Id=$i]", i=uri[1:])
            data = _canonical(target)
        else:
            data = _canonical(root, skip=signature)
        algorithm = reference.find(f"{{{_DS}}}DigestMethod").get("Algorithm")
        name = "sha1" if algorithm.endswith("sha1") else "sha256"
        digest = base64.b64encode(hashlib.new(name, data.encode()).digest()).decode()
        assert digest == reference.findtext(f"{{{_DS}}}DigestValue"), f"digest of {uri!r}"

    certificate = x509.load_der_x509_certificate(
        base64.b64decode(signature.findtext(f".//{{{_DS}}}X509Certificate"))
    )
    method = signed_info.find(f"{{{_DS}}}SignatureMethod").get("Algorithm")
    certificate.public_key().verify(
        base64.b64decode(signature.findtext(f"{{{_DS}}}SignatureValue")),
        _canonical(signed_info).encode(),
        padding.PKCS1v15(),
        hashes.SHA1() if method.endswith("sha1") else hashes.SHA256(),
    )


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

_NFE = (
    '<NFe xmlns="http://www.portalfiscal.inf.br/nfe">'
    '<infNFe Id="NFe35260112345678000199550010000000011000000010" versao="4.00">'
    "<ide><cUF>35</cUF><natOp>Venda &amp; remessa &gt; 1</natOp></ide>"
    "<emit><enderEmit><xLgr>Praça da Sé</xLgr></enderEmit></emit>"
    "</infNFe></NFe>"
)
_CTE = (
    '<CTe xmlns="http://www.portalfiscal.inf.br/cte">'
    '<infCte Id="CTe35260112345678000199570010000000011000000010" versao="4.00">'
    "<ide><cUF>35</cUF></ide><vPrest><Comp><vComp>1.00</vComp></Comp></vPrest>"
    "</infCte></CTe>"
)
_CTE_EVENT = (
    '<eventoCTe xmlns="http://www.portalfiscal.inf.br/cte" versao="4.00">'
    '<infEvento Id="ID1101113526011234567800019957001000000001100000001001">'
    "<detEvento><evCancCTe><descEvento>Cancelamento</descEvento></evCancCTe></detEvento>"
    "</infEvento></eventoCTe>"
)
_NFSE = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<DPS xmlns="http://www.sped.fazenda.gov.br/nfse" versao="1.01">\n'
    '  <infDPS Id="DPS355030821234567800019900001000000000000001">\n'
    "    <!-- indented input with a comment -->\n"
    "    <prest><end><endNac><cMun>3550308</cMun></endNac></end></prest>\n"
    "  </infDPS>\n"
    "</DPS>\n"
)

_ENVELOPED = [
    pytest.param(_NFE, "infNFe", id="nfe"),
    pytest.param(_CTE, "infCte", id="cte"),
    pytest.param(_CTE_EVENT, "infEvento", id="cte-event"),
    pytest.param(_NFSE, "infDPS", id="nfse"),
]

_FACTURAE_NS = "http://www.facturae.gob.es/formato/Versiones/Facturaev3_2_2.xml"
_PREFIXED_FACTURAE = (
    f'<fe:Facturae xmlns:fe="{_FACTURAE_NS}" xmlns:ds="{_DS}">'
    "<FileHeader><SchemaVersion>3.2.2</SchemaVersion></FileHeader>"
    "<Parties><SellerParty><LegalEntity><CorporateName>Año SA</CorporateName>"
    "</LegalEntity></SellerParty></Parties></fe:Facturae>"
)
_INDENTED_FACTURAE = (
    '<?xml-stylesheet type="text/xsl" href="a.xsl"?>\n'
    f'<Facturae xmlns="{_FACTURAE_NS}" xml:lang="es">\n'
    "  <!-- comment -->\n"
    "  <FileHeader><SchemaVersion>3.2.2</SchemaVersion></FileHeader>\n"
    "</Facturae>\n"
)
_FACTURAE = [
    pytest.param(_PREFIXED_FACTURAE, id="prefixed-root"),
    pytest.param(_INDENTED_FACTURAE, id="default-namespace-indented"),
]


def _sign_enveloped(xml: str, element: str, p12: Path) -> tuple[XMLDSigSigner, bytes]:
    signer = XMLDSigSigner(
        XMLDSigSignerConfig(
            cert_path=str(p12), cert_password="test", signed_element_local_name=element
        )
    )
    return signer, signer.sign(xml.encode())


def _sign_xades(xml: str, p12: Path) -> tuple[XAdESEPESSigner, bytes]:
    signer = XAdESEPESSigner(
        XAdESSignerConfig(
            cert_path=str(p12),
            cert_password="test",
            signature_policy_id="http://www.facturae.es/politica.pdf",
            signature_policy_hash=base64.b64encode(b"\x00" * 32).decode(),
            claimed_role="emisor",
        )
    )
    return signer, signer.sign(xml.encode())


class TestXMLDSigVerifies:
    @pytest.mark.parametrize(("xml", "element"), _ENVELOPED)
    def test_independent_check(self, xml: str, element: str, p12_path: Path) -> None:
        _, signed = _sign_enveloped(xml, element, p12_path)
        _assert_independently_valid(signed)

    @pytest.mark.parametrize(("xml", "element"), _ENVELOPED)
    def test_verify(self, xml: str, element: str, p12_path: Path) -> None:
        signer, signed = _sign_enveloped(xml, element, p12_path)
        assert signer.verify(signed) is True

    def test_signature_has_no_namespace_prefix(self, p12_path: Path) -> None:
        _, signed = _sign_enveloped(_NFE, "infNFe", p12_path)
        assert f'<Signature xmlns="{_DS}">'.encode() in signed
        assert b"ds:" not in signed

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            (b"<cUF>35</cUF>", b"<cUF>33</cUF>"),
            (b'versao="4.00"', b'versao="3.10"'),
            (b"2000/09/xmldsig#rsa-sha1", b"2001/04/xmldsig-more#rsa-sha256"),
        ],
    )
    def test_tampered_document_fails(self, old: bytes, new: bytes, p12_path: Path) -> None:
        signer, signed = _sign_enveloped(_NFE, "infNFe", p12_path)
        assert old in signed
        assert signer.verify(signed.replace(old, new)) is False

    def test_second_element_with_the_same_id_fails(self, p12_path: Path) -> None:
        signer, signed = _sign_enveloped(_NFE, "infNFe", p12_path)
        extra = b'<infNFe Id="NFe35260112345678000199550010000000011000000010"/></NFe>'
        assert signer.verify(signed.replace(b"</NFe>", extra)) is False

    def test_reference_to_another_element_fails(self, p12_path: Path) -> None:
        _, signed = _sign_enveloped(_NFE, "infNFe", p12_path)
        other = XMLDSigSigner(XMLDSigSignerConfig("", signed_element_local_name="infCte"))
        assert other.verify(signed) is False

    def test_unsigned_document_raises(self) -> None:
        with pytest.raises(ValueError, match="one ds:Signature"):
            XMLDSigSigner(XMLDSigSignerConfig("")).verify(_NFE.encode())


class TestXAdESVerifies:
    @pytest.mark.parametrize("xml", _FACTURAE)
    def test_independent_check(self, xml: str, p12_path: Path) -> None:
        _, signed = _sign_xades(xml, p12_path)
        _assert_independently_valid(signed)

    @pytest.mark.parametrize("xml", _FACTURAE)
    def test_verify(self, xml: str, p12_path: Path) -> None:
        signer, signed = _sign_xades(xml, p12_path)
        assert signer.verify(signed) is True

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            (b"3.2.2</SchemaVersion>", b"3.2.1</SchemaVersion>"),
            (b">emisor<", b">receptor<"),
        ],
    )
    def test_tampered_document_fails(self, old: bytes, new: bytes, p12_path: Path) -> None:
        signer, signed = _sign_xades(_PREFIXED_FACTURAE, p12_path)
        assert old in signed
        assert signer.verify(signed.replace(old, new)) is False

    def test_replaced_certificate_fails(self, p12_path: Path, tmp_path: Path) -> None:
        signer, signed = _sign_xades(_PREFIXED_FACTURAE, p12_path)
        other = tmp_path / "other.p12"
        _generate_test_p12(other)
        old = base64.b64encode(_load_pkcs12(str(p12_path), "test").cert_der)
        new = base64.b64encode(_load_pkcs12(str(other), "test").cert_der)
        assert signer.verify(signed.replace(old, new)) is False


def test_canonicalize_c14n11_of_a_subelement() -> None:
    root = etree.fromstring('<a xmlns="urn:d"><S><I><T><U/></T></I></S></a>')
    assert canonicalize_c14n11(root[0]) == b'<S xmlns="urn:d"><I><T><U></U></T></I></S>'


# ---------------------------------------------------------------------------
# CAdES
# ---------------------------------------------------------------------------

# id-aa-signingCertificateV2, 1.2.840.113549.1.9.16.2.47
_SIGNING_CERTIFICATE_V2 = bytes.fromhex("060b2a864886f70d010910022f")
_CONTENT = b"<FatturaElettronica/>\n" * 100


def _openssl_3() -> str | None:
    """Return an OpenSSL 3 binary, which checks CAdES attributes, if installed."""
    for candidate in ("/opt/homebrew/opt/openssl@3/bin/openssl", shutil.which("openssl")):
        if candidate and Path(candidate).exists():
            version = subprocess.run([candidate, "version"], capture_output=True, text=True)
            if version.stdout.startswith("OpenSSL 3"):
                return candidate
    return None


class TestCAdESSigningCertificate:
    def _sign(self, p12_path: Path) -> bytes:
        config = CAdESSignerConfig(cert_path=str(p12_path), cert_password="test")
        return CAdESSigner(config).sign(_CONTENT)

    def test_attribute_holds_the_certificate_hash(self, p12_path: Path) -> None:
        signed = self._sign(p12_path)
        certificate = _load_pkcs12(str(p12_path), "test")
        assert signed.count(_SIGNING_CERTIFICATE_V2) == 1
        after = signed.split(_SIGNING_CERTIFICATE_V2)[1]
        assert certificate.cert_sha256 in after

    def test_openssl_verifies_as_cades(self, p12_path: Path, tmp_path: Path) -> None:
        openssl = _openssl_3()
        if openssl is None:
            pytest.skip("OpenSSL 3 is not installed")
        certificate = x509.load_der_x509_certificate(_load_pkcs12(str(p12_path), "test").cert_der)
        (tmp_path / "cert.pem").write_bytes(certificate.public_bytes(Encoding.PEM))
        (tmp_path / "in.p7m").write_bytes(self._sign(p12_path))
        command = [openssl, "cms", "-verify", "-cades", "-binary", "-inform", "DER"]
        command += ["-in", str(tmp_path / "in.p7m"), "-CAfile", str(tmp_path / "cert.pem")]
        command += ["-purpose", "any", "-out", str(tmp_path / "content")]
        done = subprocess.run(command, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        assert (tmp_path / "content").read_bytes() == _CONTENT


_NFE_WITH_MARKUP = _NFE.replace("<cUF>35</cUF>", "<cUF>3<!-- c -->5<?x y?></cUF>")


class TestSignaturesKeepCommentsAndInstructions:
    """Readers drop this markup; signing and verification work on the full tree."""

    def test_signed_output_keeps_the_markup(self, p12_path: Path) -> None:
        assert _NFE_WITH_MARKUP != _NFE
        signer, signed = _sign_enveloped(_NFE_WITH_MARKUP, "infNFe", p12_path)

        assert b"3<!-- c -->5<?x y?>" in signed
        assert signer.verify(signed) is True

    def test_an_instruction_added_after_signing_is_detected(self, p12_path: Path) -> None:
        signer, signed = _sign_enveloped(_NFE, "infNFe", p12_path)
        tampered = signed.replace(b"<cUF>35</cUF>", b"<cUF>3<?x y?>5</cUF>")

        assert signer.verify(tampered) is False
