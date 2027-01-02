"""Digital signature ABCs and concrete implementations for e-invoicing XML.

Public API
----------
BaseDocumentSigner
    Abstract base class for all document-level signers. Extend this for any
    new signing standard (ZATCA stamp, Sello Digital, etc.).

XAdESSignerConfig, XAdESEPESSigner
    Concrete XAdES-EPES implementation for ES Facturae and TicketBAI.
    Requires the [xml-sign] optional extra:
        pip install 'mcp-einvoicing-core[xml-sign]'

XMLDSigSignerConfig, XMLDSigSigner
    Plain enveloped XML-DSig implementation (not XAdES) for BR NF-e/NFC-e.
    Requires the [xml-sign] optional extra.

CAdESSignerConfig, CAdESSigner
    CAdES-BES (CMS/PKCS#7) attached signature for IT FatturaPA (.xml.p7m)
    and FR Chorus Pro. Requires the [xml-sign] optional extra.

SelloDigitalSignerConfig, SelloDigitalSigner
    MX CFDI 4.0 Sello Digital: SHA-256 digest of the cadena original,
    RSA-PKCS#1v1.5-signed with the emisor's CSD private key, Base64-encoded.
    Not an XML-embedded signature element like the other three signers —
    populates the Comprobante's NoCertificado/Certificado/Sello attributes
    directly. Requires the [xml-sign] optional extra.

Used by:
  ES — Facturae 3.2.2 (Orden EHA/962/2007 signature policy)
  ES — TicketBAI (per-province policy OIDs: Álava, Gipuzkoa, Bizkaia)
  BR — NF-e/NFC-e (enveloped XML-DSig over infNFe, RSA-SHA1 per MOC 7.0
       Table 4-2; CT-e/NFS-e expected to reuse the same signer)
  IT — FatturaPA (CAdES-BES .xml.p7m or XAdES-BES .xml, per SDI spec v1.8.4 s2.1)
  MX — CFDI 4.0 Sello Digital (Anexo 20 RMF, "Generación de sellos digitales")
  [NEED: FR Chorus Pro CAdES attachment path — confirm whether XAdES applies]
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from lxml import etree

from mcp_einvoicing_core.xml_utils import _parse_untrusted

# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


class BaseDocumentSigner(ABC):
    """Abstract base class for all document-level signers.

    Lifecycle contract for all concrete implementations:

    1. ``load_credentials()`` — load private key + certificate into memory
       (PKCS#12, HSM slot, environment-supplied key). Called automatically
       by ``sign()`` on first use; may also be called explicitly to pre-warm.
    2. ``sign(document)`` — apply the algorithm-specific signature and return
       the signed document.
    3. ``verify(signed_document)`` — verify that the embedded signature is
       cryptographically valid.

    Concrete implementations cover different signing standards:

    - ``XAdESEPESSigner`` — XAdES-EPES enveloped XML signature
      (ES Facturae / TicketBAI; ETSI TS 101 903)
    - ``XMLDSigSigner`` — plain enveloped XML-DSig, no XAdES qualifying
      properties (BR NF-e/NFC-e; CT-e/NFS-e expected to reuse)
    - ``CAdESSigner`` — CAdES-BES attached CMS/PKCS#7 signature
      (IT FatturaPA .xml.p7m; FR Chorus Pro PDF/A-3)
    - ``SelloDigitalSigner`` — MX CFDI Sello Digital (RSA-SHA256 + base64)
    - [Future] ZATCASigner — ZATCA cryptographic stamp (HSM-backed, SA Phase 2)

    All implementations must satisfy two invariants:
    1. ``sign(document)`` is idempotent for the same *document* + credential pair.
    2. ``sign(document)`` never mutates *document* in place.
    """

    @abstractmethod
    def load_credentials(self) -> None:
        """Load signing credentials into memory.

        Implementations load a PKCS#12 file, open an HSM slot, or read an
        environment-supplied key. After this method returns the instance must
        hold the private key and certificate material needed by ``sign()``.

        Called automatically by ``sign()`` on first use. May also be called
        explicitly to validate credentials at startup before the first document
        is signed.

        Raises:
            ImportError: If a required cryptographic library is not installed.
            ValueError: If the credential store is missing, corrupt, or
                incompatible with this signer.
        """

    @abstractmethod
    def sign(self, document: bytes) -> bytes:
        """Sign *document* and return the signed result.

        Implementations must call ``load_credentials()`` if credentials have
        not been loaded yet (lazy initialisation is acceptable).

        Args:
            document: Raw document bytes to sign. The format (XML, PDF, JSON)
                is determined by the concrete signer.

        Returns:
            Signed document bytes. The embedding strategy (enveloped, detached,
            attached) and output format are implementation-specific.

        Raises:
            ImportError: If a required signing library is not installed.
            ValueError: If signing material is missing, invalid, or incompatible
                with the document format.
        """

    @abstractmethod
    def verify(self, signed_document: bytes) -> bool:
        """Return True if the signature embedded in *signed_document* is valid.

        Args:
            signed_document: Signed document bytes in the same format returned
                by ``sign()``.

        Returns:
            True if the signature is cryptographically valid. Implementations
            may additionally check certificate trust chains and policy OIDs
            where feasible; document any limitations in the concrete class.

        Raises:
            ImportError: If a required verification library is not installed.
            ValueError: If the document format is unrecognised or malformed.
        """


# XML namespace constants
_DS = "http://www.w3.org/2000/09/xmldsig#"
_XADES = "http://uri.etsi.org/01903/v1.3.2#"
_DS_PREFIX = "ds"
_XADES_PREFIX = "xades"

# Algorithm URIs
_C14N_ALG = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
_SIGN_ALG = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
_DIGEST_ALG = "http://www.w3.org/2001/04/xmlenc#sha256"
_ENVELOPED_TRANSFORM = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
_SIGNED_PROPS_TYPE = "http://uri.etsi.org/01903#SignedProperties"

# Additional algorithm URIs used by XMLDSigSigner (configurable; NF-e
# historically uses RSA-SHA1, confirmed against MOC 7.0 Table 4-2)
_RSA_SHA1_SIGN_ALG = "http://www.w3.org/2000/09/xmldsig#rsa-sha1"
_RSA_SHA256_SIGN_ALG = _SIGN_ALG
_SHA1_DIGEST_ALG = "http://www.w3.org/2000/09/xmldsig#sha1"
_SHA256_DIGEST_ALG = _DIGEST_ALG

# Maps a SignatureMethod algorithm URI to the `cryptography` hash-algorithm
# name expected by _sign_bytes().
_SIGN_ALG_HASH_NAMES = {
    _RSA_SHA1_SIGN_ALG: "sha1",
    _RSA_SHA256_SIGN_ALG: "sha256",
}

# Maps a DigestMethod algorithm URI to the hashlib algorithm name expected
# by _digest_b64().
_DIGEST_ALG_HASH_NAMES = {
    _SHA1_DIGEST_ALG: "sha1",
    _SHA256_DIGEST_ALG: "sha256",
}


@dataclass
class XAdESSignerConfig:
    """Configuration for XAdES-EPES signing.

    Attributes:
        cert_path: Path to the PKCS#12 (.p12 / .pfx) certificate file.
        cert_password: Passphrase for the PKCS#12 file, or ``None`` if
            unprotected.
        signature_policy_id: URI of the signature policy (ETSI TS 101 733).
            Required for EPES; ``None`` produces an implied-policy XAdES-BES.
        signature_policy_hash: Base64-encoded SHA-256 digest of the policy
            document. Required when *signature_policy_id* is set.
        signature_policy_hash_alg: Algorithm URI for the policy hash.
            Defaults to SHA-256.
        claimed_role: Optional signer role (e.g. ``"supplier"``).
    """

    cert_path: str
    cert_password: str | None = None
    signature_policy_id: str | None = None
    signature_policy_hash: str | None = None
    signature_policy_hash_alg: str = _DIGEST_ALG
    claimed_role: str | None = None


@dataclass
class _CertInfo:
    """Parsed certificate material needed for signature construction."""

    cert_der: bytes
    cert_sha256: bytes
    issuer_dn: str
    serial_number: int
    private_key: object = field(repr=False)


def _load_pkcs12(cert_path: str, cert_password: str | None) -> _CertInfo:
    """Load a PKCS#12 file and return the signing material."""
    try:
        from cryptography.hazmat.primitives.serialization import Encoding  # noqa: PLC0415
        from cryptography.hazmat.primitives.serialization.pkcs12 import (  # noqa: PLC0415
            load_pkcs12,
        )
    except ImportError as exc:
        raise ImportError(
            "cryptography>=42.0.0 is required for XAdES signing. "
            "Install: pip install 'mcp-einvoicing-core[xml-sign]'"
        ) from exc

    with open(cert_path, "rb") as fh:
        raw = fh.read()

    password = cert_password.encode() if cert_password else None
    p12 = load_pkcs12(raw, password)

    if p12.cert is None:
        raise ValueError(f"No certificate found in PKCS#12 file: {cert_path}")
    if p12.key is None:
        raise ValueError(f"No private key found in PKCS#12 file: {cert_path}")

    cert = p12.cert.certificate
    cert_der = cert.public_bytes(Encoding.DER)
    cert_sha256 = hashlib.sha256(cert_der).digest()

    # Build issuer DN in RFC 4514 style (reversed RDN order for XMLDSig)
    issuer_dn = cert.issuer.rfc4514_string()

    return _CertInfo(
        cert_der=cert_der,
        cert_sha256=cert_sha256,
        issuer_dn=issuer_dn,
        serial_number=cert.serial_number,
        private_key=p12.key,
    )


def load_certificate_der(cert_path: str, cert_password: str | None = None) -> bytes:
    """Return the DER-encoded public certificate bytes from a PKCS#12 file.

    Public wrapper around the internal PKCS#12 loader for country packages
    that need the certificate's public bytes to build platform-specific
    authentication claims (e.g. ES FACe's JWS ``username`` claim, a SHA-1
    digest of the certificate) without reaching into private core symbols
    or the private key.

    Args:
        cert_path: Path to the PKCS#12 (.p12/.pfx) file.
        cert_password: Passphrase for the file, or None if unprotected.

    Returns:
        DER-encoded certificate bytes (base64-encode these for a "clean PEM"
        form: no BEGIN/END markers, no line breaks).
    """
    return _load_pkcs12(cert_path, cert_password).cert_der


def _qn(ns: str, local: str) -> str:
    """Return a Clark-notation qualified name ``{ns}local``."""
    return f"{{{ns}}}{local}"


def _make_element(
    ns: str,
    prefix: str,
    local: str,
    nsmap: dict[str, str] | None = None,
    text: str | None = None,
    attrib: dict[str, str] | None = None,
) -> etree._Element:
    """Create an lxml element with the given namespace and optional content."""
    full_nsmap = {prefix: ns}
    if nsmap:
        full_nsmap.update(nsmap)
    elem = etree.Element(_qn(ns, local), nsmap=full_nsmap)
    if attrib:
        for k, v in attrib.items():
            elem.set(k, v)
    if text is not None:
        elem.text = text
    return elem


_XML_ATTRIBUTE_PREFIX = "{http://www.w3.org/XML/1998/namespace}"


def _parse_as_received(data: bytes) -> etree._Element:
    """Parse untrusted XML and keep comments and processing instructions.

    Signing returns the document as given, and canonicalisation includes
    processing instructions.
    """
    return _parse_untrusted(data, huge_tree=False, keep_markup=True)


def _c14n(element: etree._Element) -> bytes:
    """Return *element* as Canonical XML 1.0 without comments, in its context.

    The result depends on where the element sits: namespaces and ``xml:*``
    attributes of its ancestors are part of it. Attach an element to its
    document before canonicalising it for a signature.

    ``etree.tostring(method="c14n")`` adds ``xmlns=""`` to deeper descendants of a
    sub-element, and of a root element that has a processing instruction or a
    comment beside it. The element is therefore always copied out as a document
    of its own first. Nodes outside the element are not part of the result.
    """
    # The plain serialisation declares every namespace in scope.
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    copy = etree.fromstring(etree.tostring(element, with_tail=False), parser)
    for ancestor in element.iterancestors():  # nearest first
        for name, value in ancestor.attrib.items():
            if str(name).startswith(_XML_ATTRIBUTE_PREFIX) and name not in copy.attrib:
                copy.set(name, value)
    return bytes(etree.tostring(copy, method="c14n", with_comments=False))


def _sha256_b64(data: bytes) -> str:
    """Return base64-encoded SHA-256 digest of *data*."""
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def _digest_b64(data: bytes, digest_algorithm: str) -> str:
    """Return the base64-encoded digest of *data* using *digest_algorithm*.

    Args:
        data: Bytes to digest.
        digest_algorithm: A ``ds:DigestMethod`` algorithm URI. Recognised
            values are SHA-1 and SHA-256; unrecognised URIs fall back to
            SHA-256.
    """
    hash_name = _DIGEST_ALG_HASH_NAMES.get(digest_algorithm, "sha256")
    return base64.b64encode(hashlib.new(hash_name, data).digest()).decode()


def _build_signed_properties(
    sp_id: str,
    signing_time: str,
    cert_info: _CertInfo,
    config: XAdESSignerConfig,
) -> etree._Element:
    """Build the xades:SignedProperties element."""
    nsmap = {_DS_PREFIX: _DS, _XADES_PREFIX: _XADES}
    sp = etree.Element(_qn(_XADES, "SignedProperties"), nsmap=nsmap)
    sp.set("Id", sp_id)

    ssp = etree.SubElement(sp, _qn(_XADES, "SignedSignatureProperties"))

    # SigningTime
    etree.SubElement(ssp, _qn(_XADES, "SigningTime")).text = signing_time

    # SigningCertificateV2
    sc = etree.SubElement(ssp, _qn(_XADES, "SigningCertificateV2"))
    cert_elem = etree.SubElement(sc, _qn(_XADES, "Cert"))
    cd = etree.SubElement(cert_elem, _qn(_XADES, "CertDigest"))
    dm = etree.SubElement(cd, _qn(_DS, "DigestMethod"))
    dm.set("Algorithm", _DIGEST_ALG)
    etree.SubElement(cd, _qn(_DS, "DigestValue")).text = base64.b64encode(
        cert_info.cert_sha256
    ).decode()
    isv = etree.SubElement(cert_elem, _qn(_XADES, "IssuerSerialV2"))
    # IssuerSerialV2 encodes the ASN.1 IssuerSerial as base64 DER; for
    # interoperability we include the text form and the serial number.
    # [NEED: verify exact encoding for Facturae/TicketBAI policy validation]
    isv.text = base64.b64encode(
        f"{cert_info.issuer_dn},{cert_info.serial_number}".encode()
    ).decode()

    # SignaturePolicyIdentifier (EPES only)
    if config.signature_policy_id:
        spi = etree.SubElement(ssp, _qn(_XADES, "SignaturePolicyIdentifier"))
        spid = etree.SubElement(spi, _qn(_XADES, "SignaturePolicyId"))
        sig_pol_id = etree.SubElement(spid, _qn(_XADES, "SigPolicyId"))
        etree.SubElement(sig_pol_id, _qn(_XADES, "Identifier")).text = config.signature_policy_id
        if config.signature_policy_hash:
            sph = etree.SubElement(spid, _qn(_XADES, "SigPolicyHash"))
            hash_dm = etree.SubElement(sph, _qn(_DS, "DigestMethod"))
            hash_dm.set("Algorithm", config.signature_policy_hash_alg)
            etree.SubElement(sph, _qn(_DS, "DigestValue")).text = config.signature_policy_hash

    # ClaimedRole (optional)
    if config.claimed_role:
        sr = etree.SubElement(ssp, _qn(_XADES, "SignerRole"))
        cr = etree.SubElement(sr, _qn(_XADES, "ClaimedRoles"))
        etree.SubElement(cr, _qn(_XADES, "ClaimedRole")).text = config.claimed_role

    return sp


def _build_signed_info(
    doc_digest: str,
    sp_ref_id: str,
    sp_digest: str,
) -> etree._Element:
    """Build the ds:SignedInfo element with two References."""
    nsmap = {_DS_PREFIX: _DS}
    si = etree.Element(_qn(_DS, "SignedInfo"), nsmap=nsmap)

    cm = etree.SubElement(si, _qn(_DS, "CanonicalizationMethod"))
    cm.set("Algorithm", _C14N_ALG)

    sm = etree.SubElement(si, _qn(_DS, "SignatureMethod"))
    sm.set("Algorithm", _SIGN_ALG)

    # Reference 1: the document itself (enveloped transform)
    ref1 = etree.SubElement(si, _qn(_DS, "Reference"))
    ref1.set("URI", "")
    transforms = etree.SubElement(ref1, _qn(_DS, "Transforms"))
    t = etree.SubElement(transforms, _qn(_DS, "Transform"))
    t.set("Algorithm", _ENVELOPED_TRANSFORM)
    dm1 = etree.SubElement(ref1, _qn(_DS, "DigestMethod"))
    dm1.set("Algorithm", _DIGEST_ALG)
    etree.SubElement(ref1, _qn(_DS, "DigestValue")).text = doc_digest

    # Reference 2: the XAdES SignedProperties
    ref2 = etree.SubElement(si, _qn(_DS, "Reference"))
    ref2.set("Id", sp_ref_id)
    ref2.set("Type", _SIGNED_PROPS_TYPE)
    ref2.set("URI", f"#{sp_ref_id.replace('Ref-', '')}")
    dm2 = etree.SubElement(ref2, _qn(_DS, "DigestMethod"))
    dm2.set("Algorithm", _DIGEST_ALG)
    etree.SubElement(ref2, _qn(_DS, "DigestValue")).text = sp_digest

    return si


def _build_key_info(cert_info: _CertInfo, prefix: str | None = _DS_PREFIX) -> etree._Element:
    """Build the ds:KeyInfo element with the signer certificate."""
    ki = etree.Element(_qn(_DS, "KeyInfo"), nsmap={prefix: _DS})  # type: ignore[dict-item]
    x509_data = etree.SubElement(ki, _qn(_DS, "X509Data"))
    etree.SubElement(x509_data, _qn(_DS, "X509Certificate")).text = base64.b64encode(
        cert_info.cert_der
    ).decode()
    return ki


def _sign_bytes(private_key: object, data: bytes, hash_algorithm: str = "sha256") -> bytes:
    """RSA-sign *data* with *private_key* using PKCS#1 v1.5 padding.

    Args:
        private_key: An RSA private key object from ``cryptography``.
        data: Bytes to sign (typically the C14N of a ``ds:SignedInfo``).
        hash_algorithm: ``"sha1"`` or ``"sha256"``. Defaults to ``"sha256"``
            for XAdES; ``XMLDSigSigner`` passes the algorithm derived from
            its configured ``SignatureMethod``.
    """
    try:
        from cryptography.hazmat.primitives import hashes  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric import padding  # noqa: PLC0415
    except ImportError as exc:
        raise ImportError(
            "cryptography>=42.0.0 is required for XML signing. "
            "Install: pip install 'mcp-einvoicing-core[xml-sign]'"
        ) from exc
    hash_obj = {"sha1": hashes.SHA1(), "sha256": hashes.SHA256()}[hash_algorithm]
    return private_key.sign(data, padding.PKCS1v15(), hash_obj)  # type: ignore[union-attr]


@dataclass(frozen=True)
class PEMSigningMaterial:
    """Private key and certificate loaded from PEM, for platform-specific signatures.

    Attributes:
        private_key: RSA or elliptic-curve private key from ``cryptography``.
            Left out of ``repr`` so it does not reach logs.
        certificate_der: DER-encoded certificate.
        certificate_sha256: SHA-256 digest of *certificate_der* (raw bytes).
        issuer_dn: Issuer name as an RFC 4514 string.
        serial_number: Certificate serial number.
        public_key_der: DER ``SubjectPublicKeyInfo`` of the certificate key.
        certificate_signature: The issuer's signature on the certificate.
    """

    private_key: object = field(repr=False)
    certificate_der: bytes
    certificate_sha256: bytes
    issuer_dn: str
    serial_number: int
    public_key_der: bytes
    certificate_signature: bytes


def load_pem_signing_material(
    key_pem: bytes, cert_pem: bytes, password: bytes | None = None
) -> PEMSigningMaterial:
    """Load a PEM private key and its PEM certificate.

    Args:
        key_pem: PEM-encoded private key (RSA or elliptic curve).
        cert_pem: PEM-encoded certificate. With several certificates, the first
            one is used.
        password: Passphrase of the private key, or ``None`` if unprotected.

    Returns:
        The key and the certificate fields a signature needs.

    Raises:
        ValueError: If either input cannot be parsed, or if the key does not
            belong to the certificate.
        TypeError: If *password* does not fit the key's encryption state.
    """
    from cryptography import x509  # noqa: PLC0415
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415

    private_key = serialization.load_pem_private_key(key_pem, password=password)
    cert = x509.load_pem_x509_certificate(cert_pem)

    def _spki(public_key: Any) -> bytes:
        return bytes(
            public_key.public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )

    public_key_der = _spki(cert.public_key())
    if _spki(private_key.public_key()) != public_key_der:
        raise ValueError("The private key does not match the certificate.")

    certificate_der = cert.public_bytes(serialization.Encoding.DER)
    return PEMSigningMaterial(
        private_key=private_key,
        certificate_der=certificate_der,
        certificate_sha256=hashlib.sha256(certificate_der).digest(),
        issuer_dn=cert.issuer.rfc4514_string(),
        serial_number=cert.serial_number,
        public_key_der=public_key_der,
        certificate_signature=cert.signature,
    )


def sign_data(
    private_key: object,
    data: bytes,
    hash_algorithm: str = "sha256",
    *,
    prehashed: bool = False,
) -> bytes:
    """Sign *data* with an RSA (PKCS#1 v1.5) or elliptic-curve (ECDSA) key.

    ECDSA signatures are returned DER-encoded. XMLDSig's ``ecdsa-sha256``
    method expects the concatenated ``r || s`` form instead; convert with
    ``cryptography``'s ``decode_dss_signature`` where that form is required.

    Args:
        private_key: RSA or elliptic-curve private key from ``cryptography``.
        data: Bytes to sign, or their digest when *prehashed* is true.
        hash_algorithm: ``"sha1"`` or ``"sha256"``.
        prehashed: Treat *data* as an already computed digest.

    Raises:
        TypeError: If *private_key* is neither an RSA nor an elliptic-curve key.
    """
    from cryptography.hazmat.primitives import hashes  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils  # noqa: PLC0415

    digest = {"sha1": hashes.SHA1(), "sha256": hashes.SHA256()}[hash_algorithm]
    algorithm = utils.Prehashed(digest) if prehashed else digest
    if isinstance(private_key, ec.EllipticCurvePrivateKey):
        return private_key.sign(data, ec.ECDSA(algorithm))
    if isinstance(private_key, rsa.RSAPrivateKey):
        return private_key.sign(data, padding.PKCS1v15(), algorithm)
    raise TypeError("private_key must be an RSA or elliptic-curve private key.")


def canonicalize_c14n11(element: etree._Element) -> bytes:
    """Canonicalise *element* as Canonical XML 1.1, without comments.

    lxml offers Canonical XML 1.0. Version 1.1 differs from it in how ``xml:*``
    attributes of omitted ancestors are inherited, so the 1.0 output is also the
    1.1 output when no ancestor of *element* carries such an attribute. That
    case is the only one supported.

    Raises:
        ValueError: If an ancestor of *element* has an ``xml:*`` attribute.
    """
    for ancestor in element.iterancestors():
        if any(str(name).startswith(_XML_ATTRIBUTE_PREFIX) for name in ancestor.attrib):
            raise ValueError("C14N 1.1 with inherited xml:* attributes is not supported.")
    return _c14n(element)


def _without_signature(signed_document: bytes) -> etree._ElementTree:
    """Apply the enveloped-signature transform to a document with one signature."""
    root = _parse_as_received(signed_document)
    signature = next(root.iter(_qn(_DS, "Signature")))
    parent = signature.getparent()
    if parent is None:
        raise ValueError("The document root is a ds:Signature: nothing is enveloped.")
    # lxml removes the following text with the element; the transform keeps it.
    if signature.tail:
        previous = signature.getprevious()
        if previous is None:
            parent.text = (parent.text or "") + signature.tail
        else:
            previous.tail = (previous.tail or "") + signature.tail
    parent.remove(signature)
    return root.getroottree()


def _required(parent: etree._Element, local: str) -> etree._Element:
    child = parent.find(_qn(_DS, local))
    if child is None:
        raise ValueError(f"ds:{local} is missing from the signature.")
    return child


def _decode_base64(element: etree._Element) -> bytes:
    try:
        return base64.b64decode("".join((element.text or "").split()), validate=True)
    except ValueError as exc:
        raise ValueError(f"{etree.QName(element).localname} is not valid base64.") from exc


@dataclass
class _VerifiedSignature:
    """What a cryptographically valid enveloped signature covers."""

    signature: etree._Element
    certificate_der: bytes
    covers_document: bool
    elements: list[etree._Element]  # targets of the "#id" references


def _verify_enveloped(signed_document: bytes, id_attribute: str) -> _VerifiedSignature | None:
    """Check the Reference digests and the SignatureValue of a signed document.

    Supports Canonical XML 1.0, the enveloped-signature transform, SHA-1 and
    SHA-256, RSA PKCS#1 v1.5, and the references ``""`` and ``"#id"``.

    Returns:
        The covered parts, or ``None`` if a digest or the signature is wrong.

    Raises:
        ValueError: If the document does not hold exactly one signature, or the
            signature is incomplete or uses something not listed above.
    """
    from cryptography import x509  # noqa: PLC0415
    from cryptography.exceptions import InvalidSignature  # noqa: PLC0415
    from cryptography.hazmat.primitives import hashes  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: PLC0415

    root = _parse_as_received(signed_document)
    signatures = list(root.iter(_qn(_DS, "Signature")))
    if len(signatures) != 1:
        raise ValueError(f"Expected one ds:Signature element, found {len(signatures)}.")
    signature = signatures[0]
    signed_info = _required(signature, "SignedInfo")
    if _required(signed_info, "CanonicalizationMethod").get("Algorithm") != _C14N_ALG:
        raise ValueError("Unsupported CanonicalizationMethod.")

    covers_document = False
    elements: list[etree._Element] = []
    references = signed_info.findall(_qn(_DS, "Reference"))
    if not references:
        raise ValueError("ds:SignedInfo has no ds:Reference.")
    for reference in references:
        uri = reference.get("URI")
        transforms = [t.get("Algorithm") for t in reference.iterfind(f"{_qn(_DS, 'Transforms')}/*")]
        if any(t not in (_ENVELOPED_TRANSFORM, _C14N_ALG) for t in transforms):
            raise ValueError(f"Unsupported transform in the Reference {uri!r}.")
        algorithm = _required(reference, "DigestMethod").get("Algorithm", "")
        if algorithm not in _DIGEST_ALG_HASH_NAMES:
            raise ValueError(f"Unsupported DigestMethod: {algorithm!r}.")

        if uri == "":
            if _ENVELOPED_TRANSFORM not in transforms:
                return None
            data = etree.tostring(
                _without_signature(signed_document), method="c14n", with_comments=False
            )
            covers_document = True
        elif uri and uri.startswith("#"):
            targets = [e for e in root.iter(etree.Element) if e.get(id_attribute) == uri[1:]]
            # Two elements with one Id would let the signed one differ from the read one.
            if len(targets) != 1:
                return None
            if targets[0] in signature.iterancestors():
                raise ValueError(f"The Reference {uri!r} contains the signature: unsupported.")
            data = _c14n(targets[0])
            elements.append(targets[0])
        else:
            raise ValueError(f"Unsupported Reference URI: {uri!r}.")
        expected = _decode_base64(_required(reference, "DigestValue"))
        if hashlib.new(_DIGEST_ALG_HASH_NAMES[algorithm], data).digest() != expected:
            return None

    method = _required(signed_info, "SignatureMethod").get("Algorithm", "")
    if method not in _SIGN_ALG_HASH_NAMES:
        raise ValueError(f"Unsupported SignatureMethod: {method!r}.")
    certificate = signature.find(
        f"{_qn(_DS, 'KeyInfo')}/{_qn(_DS, 'X509Data')}/{_qn(_DS, 'X509Certificate')}"
    )
    if certificate is None:
        raise ValueError("The signature carries no X509Certificate.")
    certificate_der = _decode_base64(certificate)
    public_key = x509.load_der_x509_certificate(certificate_der).public_key()
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise ValueError("Only RSA certificates are supported.")
    hash_type = {"sha1": hashes.SHA1, "sha256": hashes.SHA256}[_SIGN_ALG_HASH_NAMES[method]]
    try:
        public_key.verify(
            _decode_base64(_required(signature, "SignatureValue")),
            _c14n(signed_info),
            padding.PKCS1v15(),
            hash_type(),
        )
    except InvalidSignature:
        return None
    return _VerifiedSignature(signature, certificate_der, covers_document, elements)


class XAdESEPESSigner(BaseDocumentSigner):
    """Apply an XAdES-EPES enveloped signature to an XML document.

    The signer adds a ``ds:Signature`` element as the last child of the root
    element. The document digest is computed over the original XML bytes
    (before the signature is injected) so the ``enveloped-signature`` transform
    in the ``ds:Reference`` element correctly describes what was signed.

    Example::

        config = XAdESSignerConfig(
            cert_path="/path/to/cert.p12",
            cert_password="secret",
            signature_policy_id="http://www.facturae.es/politica_de_firma/...",
            signature_policy_hash="<base64-sha256-of-policy-pdf>",
        )
        signer = XAdESEPESSigner(config)
        signed_xml = signer.sign(original_xml_bytes)
    """

    def __init__(
        self,
        config: XAdESSignerConfig,
        *,
        _preloaded_cert_info: _CertInfo | None = None,
    ) -> None:
        self._config = config
        # _preloaded_cert_info is used by the signer microservice which loads the
        # PKCS#12 once at process startup and passes the parsed material directly,
        # avoiding a second disk read and keeping the cert path out of tool handlers.
        self._cert_info: _CertInfo | None = _preloaded_cert_info

    def load_credentials(self) -> None:
        """Load the PKCS#12 certificate and private key into memory."""
        self._cert_info = _load_pkcs12(self._config.cert_path, self._config.cert_password)

    def _get_cert_info(self) -> _CertInfo:
        if self._cert_info is None:
            self.load_credentials()
        return self._cert_info  # type: ignore[return-value]

    def verify(self, signed_document: bytes) -> bool:
        """Return True if the XAdES signature of *signed_document* is valid.

        Valid means: every ``ds:Reference`` digest and the ``SignatureValue``
        match, the whole document and the signature's own
        ``xades:SignedProperties`` are covered, and the signing certificate
        digest in those properties is that of the certificate in ``ds:KeyInfo``.

        Not checked: trust in the certificate (chain, validity period,
        revocation), the signature policy, and the signing time. No credentials
        are needed.

        Raises:
            ValueError: If the document does not hold exactly one signature, or
                the signature is incomplete or uses an unsupported algorithm.
        """
        verified = _verify_enveloped(signed_document, "Id")
        if verified is None or not verified.covers_document:
            return False
        qualifying = _qn(_XADES, "QualifyingProperties")
        own = verified.signature.findall(
            f"{_qn(_DS, 'Object')}/{qualifying}/{_qn(_XADES, 'SignedProperties')}"
        )
        if len(own) != 1 or own[0] not in verified.elements:
            return False
        digests = own[0].findall(f".//{_qn(_XADES, 'CertDigest')}")
        if not digests:
            return False
        algorithm = _required(digests[0], "DigestMethod").get("Algorithm", "")
        if algorithm not in _DIGEST_ALG_HASH_NAMES:
            raise ValueError(f"Unsupported DigestMethod: {algorithm!r}.")
        actual = hashlib.new(_DIGEST_ALG_HASH_NAMES[algorithm], verified.certificate_der)
        return actual.digest() == _decode_base64(_required(digests[0], "DigestValue"))

    def cleanup(self) -> None:
        """Drop references to the private key and certificate material.

        Call from a ``try/finally`` block after each signing session to reduce
        the window during which key material is reachable in process memory.
        Python cannot truly zero ``bytes`` objects, but dropping the reference
        allows the GC to reclaim the memory sooner and prevents accidental
        re-use of the key after the session ends.

        After ``cleanup()``, the next ``sign()`` call will reload credentials
        from disk via ``load_credentials()``.
        """
        self._cert_info = None

    def sign(self, xml_bytes: bytes) -> bytes:
        """Return *xml_bytes* with an embedded XAdES-EPES signature.

        Args:
            xml_bytes: Well-formed XML document to sign.

        Returns:
            UTF-8 XML document with ``ds:Signature`` appended to the root
            element.

        Raises:
            ImportError: If ``cryptography`` is not installed.
            ValueError: If the PKCS#12 file contains no certificate or key.
        """
        cert_info = self._get_cert_info()

        # Unique IDs for this signature instance
        sig_uuid = uuid.uuid4().hex[:16]
        sig_id = f"Signature-{sig_uuid}"
        sp_id = f"SignedProperties-{sig_uuid}"
        sp_ref_id = f"Ref-{sp_id}"

        signing_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Step 1: digest the document before the signature exists, which is
        # what the enveloped-signature transform reproduces on the result.
        root = _parse_as_received(xml_bytes)
        doc_digest = _sha256_b64(_c14n(root))

        # Step 2: assemble the ds:Signature and attach it to the document.
        # Canonical XML includes inherited namespaces, so nothing inside the
        # signature can be digested or signed before it is in place.
        nsmap = {_DS_PREFIX: _DS, _XADES_PREFIX: _XADES}
        sig_elem = etree.SubElement(root, _qn(_DS, "Signature"), nsmap=nsmap)
        sig_elem.set("Id", sig_id)

        sv = etree.SubElement(sig_elem, _qn(_DS, "SignatureValue"))
        sv.set("Id", f"SignatureValue-{sig_uuid}")

        sig_elem.append(_build_key_info(cert_info))

        obj_elem = etree.SubElement(sig_elem, _qn(_DS, "Object"))
        qp = etree.SubElement(obj_elem, _qn(_XADES, "QualifyingProperties"))
        qp.set("Target", f"#{sig_id}")
        sp_elem = _build_signed_properties(sp_id, signing_time, cert_info, self._config)
        qp.append(sp_elem)

        # Step 3: digest SignedProperties in place, then sign SignedInfo in place
        si_elem = _build_signed_info(doc_digest, sp_ref_id, _sha256_b64(_c14n(sp_elem)))
        sig_elem.insert(0, si_elem)
        sig_value_bytes = _sign_bytes(cert_info.private_key, _c14n(si_elem))
        sv.text = base64.b64encode(sig_value_bytes).decode()

        return etree.tostring(root, xml_declaration=True, encoding="UTF-8")


# ---------------------------------------------------------------------------
# Plain enveloped XML-DSig (no XAdES) — BR NF-e/NFC-e and friends
# ---------------------------------------------------------------------------


@dataclass
class XMLDSigSignerConfig:
    """Configuration for plain enveloped XML-DSig signing.

    Unlike :class:`XAdESSignerConfig`, this produces a bare ``ds:Signature``
    with a single ``ds:Reference`` to a specific element by ``Id`` — no
    ``xades:QualifyingProperties``. This matches the NF-e/NFC-e signature
    shape (MOC 7.0): ``ds:Signature`` is a sibling of ``infNFe`` and the
    ``ds:Reference`` ``URI`` points at ``infNFe``'s ``Id`` attribute
    (``#NFe<chave_acesso>``).

    Attributes:
        cert_path: Path to the PKCS#12 (.p12 / .pfx) certificate file.
        cert_password: Passphrase for the PKCS#12 file, or ``None`` if
            unprotected.
        signature_algorithm: ``ds:SignatureMethod`` algorithm URI. Defaults
            to RSA-SHA1, confirmed against MOC 7.0 Table 4-2 for NF-e/NFC-e.
            XAdES-based formats hardcode SHA-256; pass the SHA-256 URI here
            if reusing this signer for a format that requires it.
        digest_algorithm: ``ds:DigestMethod`` algorithm URI used for the
            ``ds:Reference`` digest. Defaults to SHA-1, matching
            ``signature_algorithm``.
        signed_element_local_name: Local name (any namespace) of the element
            that carries the ``Id`` attribute referenced by the
            ``ds:Reference``. Defaults to ``"infNFe"`` for NF-e/NFC-e; CT-e
            and NFS-e reuse with their own element name.
        id_attribute: Name of the attribute on *signed_element_local_name*
            holding the value referenced as ``URI="#<value>"``. Defaults to
            ``"Id"``.
    """

    cert_path: str
    cert_password: str | None = None
    signature_algorithm: str = _RSA_SHA1_SIGN_ALG
    digest_algorithm: str = _SHA1_DIGEST_ALG
    signed_element_local_name: str = "infNFe"
    id_attribute: str = "Id"


def _build_xmldsig_signed_info(
    reference_uri: str,
    digest_value: str,
    signature_algorithm: str,
    digest_algorithm: str,
) -> etree._Element:
    """Build a ``ds:SignedInfo`` with a single enveloped-signature Reference.

    The ``ds:Reference/ds:Transforms`` element carries two ``ds:Transform``
    entries — enveloped-signature followed by C14N — per MOC 7.0 (NF-e/NFC-e
    signature figure, ``[Verified locally]``) and the bundled NF-e
    ``xmldsig-core-schema_v1.01.xsd``, whose ``TransformsType`` requires
    exactly two ``Transform`` elements.
    """
    si = etree.Element(_qn(_DS, "SignedInfo"), nsmap={None: _DS})  # type: ignore[dict-item]

    cm = etree.SubElement(si, _qn(_DS, "CanonicalizationMethod"))
    cm.set("Algorithm", _C14N_ALG)

    sm = etree.SubElement(si, _qn(_DS, "SignatureMethod"))
    sm.set("Algorithm", signature_algorithm)

    ref = etree.SubElement(si, _qn(_DS, "Reference"))
    ref.set("URI", reference_uri)
    transforms = etree.SubElement(ref, _qn(_DS, "Transforms"))
    t1 = etree.SubElement(transforms, _qn(_DS, "Transform"))
    t1.set("Algorithm", _ENVELOPED_TRANSFORM)
    t2 = etree.SubElement(transforms, _qn(_DS, "Transform"))
    t2.set("Algorithm", _C14N_ALG)
    dm = etree.SubElement(ref, _qn(_DS, "DigestMethod"))
    dm.set("Algorithm", digest_algorithm)
    etree.SubElement(ref, _qn(_DS, "DigestValue")).text = digest_value

    return si


class XMLDSigSigner(BaseDocumentSigner):
    """Apply a plain enveloped XML-DSig signature (no XAdES) to an XML document.

    The signer locates the element identified by
    ``config.signed_element_local_name`` (default ``infNFe``), reads its
    ``Id`` attribute, and builds a ``ds:Signature`` whose single
    ``ds:Reference`` points at that element via ``URI="#<id>"`` with the
    enveloped-signature transform. The ``ds:Signature`` element is appended
    as the last child of the document root (sibling of ``infNFe`` inside
    ``NFe``), matching the placement confirmed against MOC 7.0.

    Example::

        config = XMLDSigSignerConfig(
            cert_path="/path/to/cert.p12",
            cert_password="secret",
        )
        signer = XMLDSigSigner(config)
        signed_xml = signer.sign(unsigned_nfe_xml_bytes)
    """

    def __init__(
        self,
        config: XMLDSigSignerConfig,
        *,
        _preloaded_cert_info: _CertInfo | None = None,
    ) -> None:
        self._config = config
        self._cert_info: _CertInfo | None = _preloaded_cert_info

    def load_credentials(self) -> None:
        """Load the PKCS#12 certificate and private key into memory."""
        self._cert_info = _load_pkcs12(self._config.cert_path, self._config.cert_password)

    def _get_cert_info(self) -> _CertInfo:
        if self._cert_info is None:
            self.load_credentials()
        return self._cert_info  # type: ignore[return-value]

    def verify(self, signed_document: bytes) -> bool:
        """Return True if the XML-DSig signature of *signed_document* is valid.

        Valid means: the digest and the ``SignatureValue`` match, and the
        signature covers a ``config.signed_element_local_name`` element by its
        ``config.id_attribute``, with no second element of the same identifier.

        Not checked: trust in the certificate (chain, validity period,
        revocation). No credentials are needed.

        Raises:
            ValueError: If the document does not hold exactly one signature, or
                the signature is incomplete or uses an unsupported algorithm.
        """
        verified = _verify_enveloped(signed_document, self._config.id_attribute)
        if verified is None:
            return False
        name = self._config.signed_element_local_name
        return any(etree.QName(element).localname == name for element in verified.elements)

    def cleanup(self) -> None:
        """Drop references to the private key and certificate material.

        See :meth:`XAdESEPESSigner.cleanup` for the rationale. After
        ``cleanup()``, the next ``sign()`` call reloads credentials from
        disk via ``load_credentials()``.
        """
        self._cert_info = None

    def sign(self, xml_bytes: bytes) -> bytes:
        """Return *xml_bytes* with an embedded enveloped XML-DSig signature.

        Args:
            xml_bytes: Well-formed XML document containing an element named
                ``config.signed_element_local_name`` with an
                ``config.id_attribute`` attribute (e.g. ``<infNFe Id="NFe...">``).

        Returns:
            UTF-8 XML document with ``ds:Signature`` appended as the last
            child of the document root.

        Raises:
            ImportError: If ``cryptography`` is not installed.
            ValueError: If the PKCS#12 file contains no certificate or key,
                or if the signed element / Id attribute is missing.
        """
        cert_info = self._get_cert_info()

        root = _parse_as_received(xml_bytes)

        target = root.find(f".//{{*}}{self._config.signed_element_local_name}")
        if target is None:
            raise ValueError(
                f"No <{self._config.signed_element_local_name}> element found in document"
            )
        element_id = target.get(self._config.id_attribute)
        if not element_id:
            raise ValueError(
                f"<{self._config.signed_element_local_name}> has no "
                f"'{self._config.id_attribute}' attribute to reference"
            )
        reference_uri = f"#{element_id}"

        # Digest of the referenced element's C14N (enveloped-signature
        # transform is a no-op here: no ds:Signature exists yet inside it)
        element_digest = _digest_b64(_c14n(target), self._config.digest_algorithm)

        # Last child of the document root (sibling of infNFe inside NFe). The
        # signature uses the default namespace, without a prefix, and SignedInfo
        # is signed once it is in place.
        sig_elem = etree.SubElement(root, _qn(_DS, "Signature"), nsmap={None: _DS})  # type: ignore[dict-item]
        si_elem = _build_xmldsig_signed_info(
            reference_uri,
            element_digest,
            self._config.signature_algorithm,
            self._config.digest_algorithm,
        )
        sig_elem.append(si_elem)
        sv = etree.SubElement(sig_elem, _qn(_DS, "SignatureValue"))
        sig_elem.append(_build_key_info(cert_info, prefix=None))

        hash_name = _SIGN_ALG_HASH_NAMES.get(self._config.signature_algorithm, "sha256")
        sig_value_bytes = _sign_bytes(cert_info.private_key, _c14n(si_elem), hash_name)
        sv.text = base64.b64encode(sig_value_bytes).decode()

        return etree.tostring(root, xml_declaration=True, encoding="UTF-8")


# ---------------------------------------------------------------------------
# CAdES-BES (CMS/PKCS#7 attached signature) — IT FatturaPA and friends
# ---------------------------------------------------------------------------

# id-aa-signingCertificateV2, 1.2.840.113549.1.9.16.2.47, as a DER OBJECT IDENTIFIER
_OID_SIGNING_CERTIFICATE_V2 = bytes.fromhex("060b2a864886f70d010910022f")


def _der(tag: int, content: bytes) -> bytes:
    """Encode one DER value with a single-byte tag."""
    size = len(content)
    if size < 0x80:
        return bytes((tag, size)) + content
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes((tag, 0x80 | len(length))) + length + content


def _der_children(value: bytes) -> list[bytes]:
    """Split the content of a constructed DER value into its encoded children."""

    def _span(data: bytes, start: int) -> tuple[int, int]:
        first = data[start + 1]
        if first < 0x80:
            return start + 2, start + 2 + first
        header = start + 2 + (first & 0x7F)
        return header, header + int.from_bytes(data[start + 2 : header], "big")

    begin, end = _span(value, 0)
    children = []
    while begin < end:
        _, after = _span(value, begin)
        children.append(value[begin:after])
        begin = after
    return children


def _signing_certificate_v2(certificate_der: bytes, issuer: bytes, serial: bytes) -> bytes:
    """Build the signing-certificate-v2 attribute for a certificate.

    SigningCertificateV2 holds one ESSCertIDv2: the SHA-256 certificate hash
    (the default algorithm, so DER leaves it out) and the issuer and serial.

    Args:
        certificate_der: The signing certificate.
        issuer: The encoded issuer ``Name`` of that certificate.
        serial: Its serial number, encoded as a DER ``INTEGER``.
    """
    general_names = _der(0x30, _der(0xA4, issuer))  # one directoryName
    issuer_serial = _der(0x30, general_names + serial)
    cert_id = _der(0x30, _der(0x04, hashlib.sha256(certificate_der).digest()) + issuer_serial)
    value = _der(0x30, _der(0x30, cert_id))
    return _der(0x30, _OID_SIGNING_CERTIFICATE_V2 + _der(0x31, value))


def _add_signing_certificate(cms_der: bytes, cert_info: _CertInfo) -> bytes:
    """Add signing-certificate-v2 to a one-signer CMS SignedData and sign again.

    ``cryptography`` cannot add signed attributes, so the attribute is put into
    the structure it built, and the signature over the attributes is replaced.
    """
    content_type, explicit = _der_children(cms_der)
    (signed_data,) = _der_children(explicit)
    *head, signer_infos = _der_children(signed_data)
    (signer_info,) = _der_children(signer_infos)
    # version, sid, digestAlgorithm, [0] signedAttrs, signatureAlgorithm, signature
    parts = _der_children(signer_info)
    if len(parts) != 6 or parts[3][0] != 0xA0:
        raise ValueError("Unexpected SignerInfo structure.")
    issuer, serial = _der_children(parts[1])  # sid is an IssuerAndSerialNumber
    attribute = _signing_certificate_v2(cert_info.cert_der, issuer, serial)
    attributes = [*_der_children(parts[3]), attribute]
    content = b"".join(sorted(attributes))  # DER order of a SET OF
    parts[3] = _der(0xA0, content)
    # The signature covers the attributes tagged as a SET, not as [0].
    parts[5] = _der(0x04, sign_data(cert_info.private_key, _der(0x31, content)))
    signer_infos = _der(0x31, _der(0x30, b"".join(parts)))
    signed_data = _der(0x30, b"".join(head) + signer_infos)
    return _der(0x30, content_type + _der(0xA0, signed_data))


@dataclass
class CAdESSignerConfig:
    """Configuration for CAdES-BES (CMS/PKCS#7) signing.

    Produces an attached PKCS#7 SignedData envelope (DER-encoded) that wraps
    the original document. The output file is conventionally named ``.xml.p7m``
    for FatturaPA submissions to SDI.

    Attributes:
        cert_path: Path to the PKCS#12 (.p12 / .pfx) certificate file.
        cert_password: Passphrase for the PKCS#12 file, or ``None`` if
            unprotected.
    """

    cert_path: str
    cert_password: str | None = None


class CAdESSigner(BaseDocumentSigner):
    """Apply a CAdES-BES attached CMS/PKCS#7 signature to a document.

    The signer wraps the original document bytes inside a PKCS#7 SignedData
    structure (DER-encoded). SDI accepts this format with the ``.xml.p7m``
    extension (Specifiche tecniche SDI v1.8.4, section 2.1).

    Example::

        config = CAdESSignerConfig(
            cert_path="/path/to/cert.p12",
            cert_password="secret",
        )
        signer = CAdESSigner(config)
        p7m_bytes = signer.sign(xml_bytes)
        Path("invoice.xml.p7m").write_bytes(p7m_bytes)

    Requires ``cryptography>=42.0.0`` (the ``[xml-sign]`` optional extra).
    """

    def __init__(
        self,
        config: CAdESSignerConfig,
        *,
        _preloaded_cert_info: _CertInfo | None = None,
    ) -> None:
        self._config = config
        self._cert_info: _CertInfo | None = _preloaded_cert_info

    def load_credentials(self) -> None:
        """Load the PKCS#12 certificate and private key into memory."""
        self._cert_info = _load_pkcs12(self._config.cert_path, self._config.cert_password)

    def _get_cert_info(self) -> _CertInfo:
        if self._cert_info is None:
            self.load_credentials()
        return self._cert_info  # type: ignore[return-value]

    def verify(self, signed_document: bytes) -> bool:
        """CAdES signature verification is not yet implemented.

        Use an external CMS/PKCS#7 verifier (e.g. OpenSSL, BouncyCastle)
        to validate signatures produced by this signer.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            "CAdES signature verification is not yet implemented in CAdESSigner. "
            "Use an external CMS verifier (OpenSSL cms -verify, BouncyCastle) to "
            "validate signatures produced by this signer."
        )

    def cleanup(self) -> None:
        """Drop references to the private key and certificate material.

        See :meth:`XAdESEPESSigner.cleanup` for the rationale.
        """
        self._cert_info = None

    def sign(self, document: bytes) -> bytes:
        """Return *document* wrapped in a DER-encoded PKCS#7 SignedData envelope.

        The signed attributes include signing-certificate-v2, which binds the
        signature to the signing certificate.

        Args:
            document: Raw document bytes (typically FatturaPA XML) to sign.

        Returns:
            DER-encoded PKCS#7 SignedData bytes (the ``.p7m`` file content).

        Raises:
            ImportError: If ``cryptography`` is not installed.
            ValueError: If the PKCS#12 file contains no certificate or key.
        """
        cert_info = self._get_cert_info()

        try:
            from cryptography.hazmat.primitives import hashes  # noqa: PLC0415
            from cryptography.hazmat.primitives.serialization import (  # noqa: PLC0415
                Encoding,
                pkcs7,
            )
            from cryptography.x509 import load_der_x509_certificate  # noqa: PLC0415
        except ImportError as exc:
            raise ImportError(
                "cryptography>=42.0.0 is required for CAdES signing. "
                "Install: pip install 'mcp-einvoicing-core[xml-sign]'"
            ) from exc

        cert = load_der_x509_certificate(cert_info.cert_der)

        builder = (
            pkcs7.PKCS7SignatureBuilder()
            .set_data(document)
            .add_signer(cert, cert_info.private_key, hashes.SHA256())  # type: ignore[arg-type]
        )

        cms = builder.sign(Encoding.DER, [pkcs7.PKCS7Options.Binary])
        return _add_signing_certificate(cms, cert_info)


# ---------------------------------------------------------------------------
# MX — Sello Digital (CFDI 4.0)
# ---------------------------------------------------------------------------


@dataclass
class SelloDigitalSignerConfig:
    """Configuration for MX CFDI Sello Digital signing.

    Unlike ES/BR/IT, the CSD (Certificado de Sello Digital) is issued by SAT
    as two *separate* DER-encoded files — a public certificate (``.cer``) and
    an encrypted private key (``.key``) — not a combined PKCS#12 bundle.

    Attributes:
        cert_path: Path to the CSD's DER-encoded X.509 certificate (``.cer``).
        key_path: Path to the CSD's encrypted private key (``.key``).
            ``[Unverified]`` — no supplied SAT document confirms the exact
            container format; this loader assumes an encrypted PKCS#8 DER
            key, matching common third-party CFDI tooling. If SAT's own CSD
            issuance documentation is later supplied, verify against it.
        key_password: Passphrase protecting the private key. SAT-issued CSD
            keys are always password-protected.
        no_certificado: The CSD's 20-digit serial number, exactly as issued
            in the SAT enrollment acknowledgment ("acuse"). ``[Unverified]``
            — no supplied source documents an algorithm to derive this from
            the certificate's ASN.1 serial number field, so it is not
            derived automatically; supply it directly rather than trust an
            unconfirmed byte-decoding step for a value that determines
            whether a signed CFDI validates.
        cadena_original_xslt_path: Path to the cadena original XSLT entry
            point for the CFDI root document (e.g. ``cadenaoriginal_4_0.xslt``
            from SAT's Anexo 20 bundle). Not bundled in core — SAT's XSLT
            files are supplied by the calling country package.
        xslt_include_paths: Maps a SAT include URL (as it appears in an
            ``<xsl:include href="...">`` inside the entry-point stylesheet)
            to a local file path. The entry-point stylesheet ``xsl:include``s
            one fragment per CFDI complemento; only the fragments actually
            reachable from the documents this signer processes need a real
            local file here (e.g. the base ``utilerias.xslt`` helper
            templates, and ``Pagos/Pagos20.xslt`` if Complemento de Pagos is
            in scope).
        stub_unresolved_includes: If True (default), any ``xsl:include`` URL
            under ``http://www.sat.gob.mx/`` not listed in
            ``xslt_include_paths`` resolves to an empty no-op stylesheet
            instead of failing to compile or hitting the network. Safe for
            complemento fragments that are never reached because the
            document never contains that complemento — the corresponding
            templates simply never match. Set False to fail loudly instead
            if every include must be accounted for.
        root_local_name: Local name of the element to seal. Defaults to
            ``"Comprobante"``. The signer looks up this element with no
            namespace prefix constraint (``.//{*}<root_local_name>`` or, if
            it is the document root, the root element itself).
    """

    cert_path: str
    key_path: str
    key_password: str
    no_certificado: str
    cadena_original_xslt_path: str
    xslt_include_paths: dict[str, str] = field(default_factory=dict)
    stub_unresolved_includes: bool = True
    root_local_name: str = "Comprobante"


@dataclass
class _CSDInfo:
    """Parsed CSD material needed for Sello Digital construction."""

    cert_der: bytes
    private_key: object = field(repr=False)


def _load_csd(cert_path: str, key_path: str, key_password: str) -> _CSDInfo:
    """Load a SAT CSD (separate DER certificate + encrypted DER private key)."""
    try:
        from cryptography.hazmat.primitives.serialization import (  # noqa: PLC0415
            load_der_private_key,
        )
    except ImportError as exc:
        raise ImportError(
            "cryptography>=42.0.0 is required for Sello Digital signing. "
            "Install: pip install 'mcp-einvoicing-core[xml-sign]'"
        ) from exc

    with open(cert_path, "rb") as fh:
        cert_der = fh.read()
    with open(key_path, "rb") as fh:
        key_der = fh.read()

    private_key = load_der_private_key(key_der, password=key_password.encode())

    return _CSDInfo(cert_der=cert_der, private_key=private_key)


_STUB_XSLT = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"/>'
)


class _SATIncludeResolver(etree.Resolver):
    """Resolve ``xsl:include`` URLs in a SAT cadena original stylesheet.

    Known URLs (``xslt_include_paths``) resolve to the supplied local file.
    Any other ``http://www.sat.gob.mx/`` URL resolves to an empty no-op
    stylesheet when ``stub_unresolved_includes`` is True (the complemento
    fragment is never reached by a document that doesn't contain that
    complemento), or raises when False.

    ``lxml``'s ``Resolver.resolve()`` is called at runtime with a third
    ``context`` argument that ``lxml-stubs`` does not declare (only
    ``system_url``/``public_id``); the ``type: ignore[override]`` below is
    for that stub gap, not a real signature mismatch. Likewise
    ``resolve_filename``/``resolve_string`` are real ``etree.Resolver``
    methods missing from the stubs.
    """

    def __init__(self, known: dict[str, str], stub_unresolved: bool) -> None:
        super().__init__()
        self._known = known
        self._stub_unresolved = stub_unresolved

    def resolve(  # type: ignore[override]
        self, url: str, pubid: object, context: object
    ) -> object:
        if url in self._known:
            return self.resolve_filename(self._known[url], context)  # type: ignore[attr-defined]
        if url.startswith("http://www.sat.gob.mx/"):
            if self._stub_unresolved:
                return self.resolve_string(  # type: ignore[call-arg]
                    _STUB_XSLT, context
                )
            raise ValueError(
                f"Unresolved SAT cadena original include: {url!r}. Add it to "
                "SelloDigitalSignerConfig.xslt_include_paths or set "
                "stub_unresolved_includes=True."
            )
        return None


def _compile_cadena_original_xslt(config: SelloDigitalSignerConfig) -> etree.XSLT:
    """Compile the cadena original stylesheet with SAT includes resolved."""
    parser = etree.XMLParser()
    parser.resolvers.add(
        _SATIncludeResolver(config.xslt_include_paths, config.stub_unresolved_includes)
    )
    tree = etree.parse(config.cadena_original_xslt_path, parser)
    return etree.XSLT(tree)


class SelloDigitalSigner(BaseDocumentSigner):
    """Compute and embed a CFDI 4.0 Sello Digital (MX SAT).

    Algorithm confirmed directly against SAT's Anexo 20 ("Generación de
    sellos digitales"): SHA-2 256 digest of the cadena original, then
    RSA-encrypt the digest with the emisor's CSD private key
    (``RSAPrivateEncrypt`` in Anexo 20's terminology — PKCS#1 v1.5 padding,
    the scheme this module already uses elsewhere via ``_sign_bytes``),
    Base64-encoded. The cadena original is the XSLT-transformed
    representation of the ``Comprobante`` element, computed by the caller's
    supplied stylesheet, not reconstructed by field concatenation.

    ``NoCertificado`` is part of the cadena original and must be set (via
    ``config.no_certificado``) before ``sign()`` transforms the document.
    ``Sello`` and ``Certificado`` are **not** part of the cadena original
    (grep-confirmed against the supplied ``cadenaoriginal_4_0.xslt`` — the
    template's attribute sequence includes ``NoCertificado`` but never
    ``Sello`` or ``Certificado``) and are populated as pure output.

    Example::

        config = SelloDigitalSignerConfig(
            cert_path="/path/to/csd.cer",
            key_path="/path/to/csd.key",
            key_password="secret",
            no_certificado="30001000000500003416",
            cadena_original_xslt_path="specs/cadenaoriginal_4_0.xslt",
            xslt_include_paths={
                "http://www.sat.gob.mx/sitio_internet/cfd/2/cadenaoriginal_2_0/utilerias.xslt":
                    "specs/utilerias.xslt",
                "http://www.sat.gob.mx/sitio_internet/cfd/Pagos/Pagos20.xslt":
                    "specs/Pagos20.xslt",
            },
        )
        signer = SelloDigitalSigner(config)
        sealed_xml = signer.sign(unsealed_comprobante_xml_bytes)
    """

    def __init__(
        self,
        config: SelloDigitalSignerConfig,
        *,
        _preloaded_csd_info: _CSDInfo | None = None,
    ) -> None:
        self._config = config
        self._csd_info: _CSDInfo | None = _preloaded_csd_info
        self._transform: etree.XSLT | None = None

    def load_credentials(self) -> None:
        """Load the CSD certificate and private key into memory."""
        self._csd_info = _load_csd(
            self._config.cert_path, self._config.key_path, self._config.key_password
        )

    def _get_csd_info(self) -> _CSDInfo:
        if self._csd_info is None:
            self.load_credentials()
        return self._csd_info  # type: ignore[return-value]

    def _get_transform(self) -> etree.XSLT:
        if self._transform is None:
            self._transform = _compile_cadena_original_xslt(self._config)
        return self._transform

    def cleanup(self) -> None:
        """Drop references to the private key and certificate material.

        See :meth:`XAdESEPESSigner.cleanup` for the rationale. After
        ``cleanup()``, the next ``sign()`` call reloads credentials from
        disk via ``load_credentials()``.
        """
        self._csd_info = None

    def _cadena_original(self, root: etree._Element) -> bytes:
        result = self._get_transform()(root)
        return str(result).encode("utf-8")

    def sign(self, document: bytes) -> bytes:
        """Return *document* with ``NoCertificado``/``Certificado``/``Sello`` set.

        Args:
            document: Well-formed CFDI XML containing a
                ``config.root_local_name`` element (default ``Comprobante``).
                Any pre-existing ``Sello``/``Certificado``/``NoCertificado``
                attribute values are overwritten.

        Returns:
            UTF-8 XML document with ``NoCertificado``, ``Certificado`` and
            ``Sello`` populated on the root element.

        Raises:
            ImportError: If ``cryptography`` is not installed.
            ValueError: If the root element is missing, or the CSD files
                are missing/invalid.
        """
        csd_info = self._get_csd_info()

        root = _parse_as_received(document)
        target = root if etree.QName(root).localname == self._config.root_local_name else None
        if target is None:
            target = root.find(f".//{{*}}{self._config.root_local_name}")
        if target is None:
            raise ValueError(f"No <{self._config.root_local_name}> element found in document")

        target.set("NoCertificado", self._config.no_certificado)

        cadena_original = self._cadena_original(target)
        signature = _sign_bytes(csd_info.private_key, cadena_original, "sha256")

        target.set("Certificado", base64.b64encode(csd_info.cert_der).decode())
        target.set("Sello", base64.b64encode(signature).decode())

        return etree.tostring(root, xml_declaration=True, encoding="UTF-8")

    def verify(self, signed_document: bytes) -> bool:
        """Return True if the embedded ``Sello`` is a valid signature.

        Recomputes the cadena original from *signed_document* (via the same
        stylesheet ``sign()`` uses — ``Sello`` is not part of the cadena
        original, so its presence does not affect the recomputed string) and
        verifies it against the embedded ``Sello`` using the public key
        extracted from the embedded ``Certificado``.

        Args:
            signed_document: Signed CFDI XML bytes, as returned by ``sign()``.

        Returns:
            True if the signature is cryptographically valid.

        Raises:
            ImportError: If ``cryptography`` is not installed.
            ValueError: If the root element, ``Sello``, or ``Certificado``
                attribute is missing.
        """
        try:
            from cryptography.exceptions import InvalidSignature  # noqa: PLC0415
            from cryptography.hazmat.primitives import hashes  # noqa: PLC0415
            from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: PLC0415
            from cryptography.x509 import load_der_x509_certificate  # noqa: PLC0415
        except ImportError as exc:
            raise ImportError(
                "cryptography>=42.0.0 is required for Sello Digital verification. "
                "Install: pip install 'mcp-einvoicing-core[xml-sign]'"
            ) from exc

        root = _parse_as_received(signed_document)
        target = root if etree.QName(root).localname == self._config.root_local_name else None
        if target is None:
            target = root.find(f".//{{*}}{self._config.root_local_name}")
        if target is None:
            raise ValueError(f"No <{self._config.root_local_name}> element found in document")

        sello_b64 = target.get("Sello")
        certificado_b64 = target.get("Certificado")
        if not sello_b64:
            raise ValueError("Document has no 'Sello' attribute to verify")
        if not certificado_b64:
            raise ValueError("Document has no 'Certificado' attribute to verify against")

        signature = base64.b64decode(sello_b64)
        cert = load_der_x509_certificate(base64.b64decode(certificado_b64))
        public_key = cert.public_key()
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise ValueError(
                f"Certificado contains a {type(public_key).__name__}, not an RSA public "
                "key — a CFDI CSD certificate is always RSA."
            )

        cadena_original = self._cadena_original(target)

        try:
            public_key.verify(signature, cadena_original, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            return False
        return True
