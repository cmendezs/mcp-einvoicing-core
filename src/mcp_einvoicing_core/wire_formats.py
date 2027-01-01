"""EN 16931 wire-format serialisers and parsers: UBL 2.1 and CII UN/CEFACT.

Provides two format families, each with a serialiser (model → XML bytes) and
a parser (XML bytes → model):

    EN16931UBLSerializer   — EN16931Invoice → UBL 2.1 Invoice / CreditNote XML
    EN16931UBLParser       — UBL 2.1 Invoice / CreditNote XML → EN16931Invoice
    EN16931ExtendedUBLSerializer / EN16931ExtendedUBLParser
                           — the same with the fields of EN16931ExtendedInvoice
    EN16931CIISerializer   — EN16931Invoice → CII CrossIndustryInvoice XML
    EN16931CIIParser       — CII CrossIndustryInvoice XML → EN16931Invoice

Country packages extend these classes to add national fields:

    class ItalianUBLSerializer(EN16931UBLSerializer):
        def serialize(self, invoice: ItalianInvoice) -> bytes:
            root = self._build_root(invoice)
            # add national extensions …
            return self._to_bytes(root)

Design principles:
- All inbound XML goes through ``safe_fromstring`` (XXE/DoS protection).
- Serialisers use lxml.etree for consistent namespace handling.
- Amounts use ``format_amount`` with EN 16931 rounding rules
  (ROUND_HALF_UP for line/totals, ROUND_HALF_EVEN for VAT).
- Unit prices, percentages and quantities are written unrounded.
- Dates are ISO 8601 (YYYY-MM-DD) for UBL; YYYYMMDD format-102 for CII.

[Inference: BT/BG mappings derived from EN 16931-1:2017 Table 2 and cross-
 referenced against the FeRD ZUGFeRD 2.3.2 mapping guide and Peppol BIS 3.0
 spec. Verify against normative XSDs before production use.]
"""

from __future__ import annotations

from datetime import date, time
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from typing import Any

from lxml import etree

from mcp_einvoicing_core.en16931 import (
    EN16931Address,
    EN16931AllowanceCharge,
    EN16931Attachment,
    EN16931Delivery,
    EN16931ExtendedAddress,
    EN16931ExtendedInvoice,
    EN16931ExtendedLineItem,
    EN16931Invoice,
    EN16931ItemClassification,
    EN16931LineItem,
    EN16931Party,
    EN16931PartyIdentifier,
    EN16931PaymentMeans,
    EN16931PintAllowanceCharge,
    EN16931PintAttachment,
    EN16931PintInvoice,
    EN16931PintLineItem,
    EN16931SellerContact,
    EN16931Tax,
)
from mcp_einvoicing_core.exceptions import DocumentGenerationError
from mcp_einvoicing_core.xml_utils import format_amount, safe_fromstring

# ---------------------------------------------------------------------------
# UBL 2.1 namespace constants
# ---------------------------------------------------------------------------

_UBL_INVOICE_NS = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
_UBL_CREDIT_NOTE_NS = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"
_CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
_CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"

UBL_NSMAP: dict[str, str] = {
    "cac": _CAC,
    "cbc": _CBC,
}

# ---------------------------------------------------------------------------
# CII UN/CEFACT namespace constants
# ---------------------------------------------------------------------------

_RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
_RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
_UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"
_QDT = "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"

CII_NSMAP: dict[str, str] = {
    "rsm": _RSM,
    "ram": _RAM,
    "udt": _UDT,
    "qdt": _QDT,
}

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _q(ns: str, local: str) -> str:
    return f"{{{ns}}}{local}"


def _sub(parent: etree._Element, ns: str, local: str, text: str | None = None) -> etree._Element:
    el = etree.SubElement(parent, _q(ns, local))
    if text is not None:
        el.text = text
    return el


def _sub_opt(parent: etree._Element, ns: str, local: str, text: str | None) -> None:
    if text:
        _sub(parent, ns, local, text)


def _fmt(value: Decimal, rounding: str = ROUND_HALF_UP, decimals: int = 2) -> str:
    return format_amount(value, decimals, rounding_mode=rounding)


def _fmt_vat(value: Decimal, decimals: int = 2) -> str:
    return format_amount(value, decimals, rounding_mode=ROUND_HALF_EVEN)


def _fmt_exact(value: Decimal) -> str:
    """Write *value* unrounded, with at least two decimals and never an exponent."""
    whole, _, decimals = format(value, "f").partition(".")
    return f"{whole}.{decimals.rstrip('0').ljust(2, '0')}"


#: Category O has no VAT rate: BR-O-05, BR-O-06 and BR-O-07 forbid one.
_NO_RATE: frozenset[str] = frozenset({"O"})


def _sub_rate(
    parent: etree._Element,
    ns: str,
    local: str,
    category: str,
    rate: Decimal,
    without: frozenset[str] = _NO_RATE,
) -> None:
    """Add a VAT rate, except for the categories in *without*."""
    if category not in without:
        _sub(parent, ns, local, _fmt_exact(rate))


def _require_accounting_currency(invoice: EN16931Invoice) -> None:
    if (
        invoice.tax_total_in_accounting_currency is not None
        and not invoice.vat_accounting_currency_code
    ):
        raise DocumentGenerationError(
            "tax_total_in_accounting_currency (BT-111) needs vat_accounting_currency_code (BT-6)."
        )


def _date_ubl(d: date) -> str:
    return d.isoformat()


def _date_cii(d: date) -> str:
    return d.strftime("%Y%m%d")


def _sub_date_cii(parent: etree._Element, local: str, d: date, ns: str = _UDT) -> None:
    """Add a CII date wrapper element holding ``DateTimeString`` in format 102."""
    text = _sub(_sub(parent, _RAM, local), ns, "DateTimeString", _date_cii(d))
    text.set("format", "102")


# ---------------------------------------------------------------------------
# UBL 2.1 Serialiser
# ---------------------------------------------------------------------------


class EN16931UBLSerializer:
    """Serialise an :class:`EN16931Invoice` to UBL 2.1 XML bytes.

    The root element is ``<ubl:Invoice>`` for type code 380 and
    ``<ubl:CreditNote>`` for the type codes in ``_credit_note_type_codes``
    (381 by default). All other type codes produce an Invoice root. A subclass
    that sets ``_credit_note_as_invoice`` gets an Invoice root for 381 as well.

    Usage::

        xml_bytes = EN16931UBLSerializer().serialize(invoice)
    """

    #: Opt-in flag for country subclasses that must emit cac:ItemPriceExtension
    #: per invoice line (e.g. PINT AE ibr-104-ae/ibr-194-ae). Not part of base
    #: EN 16931 / generic Peppol BIS 3.0 — confirmed absent from the BE, DE,
    #: IT, PL, ES, SG, FR specs vendored in this workspace, present only in
    #: mcp-einvoicing-ae's PINT AE specs. Left False so existing packages'
    #: serialized output is unchanged; a subclass sets it to True to opt in.
    _emit_item_price_extension: bool = False

    #: Opt-in flag for country subclasses whose platform expects type code 381
    #: under an ``Invoice`` root with ``InvoiceTypeCode`` and ``InvoiceLine``
    #: (e.g. ZATCA in Saudi Arabia) rather than a UBL ``CreditNote``.
    _credit_note_as_invoice: bool = False

    #: Type codes (BT-3) written under a ``CreditNote`` root. A subclass adds
    #: 261 (self-billed credit note) for a platform that expects it there.
    _credit_note_type_codes: frozenset[str] = frozenset({"381"})

    #: Decimals of the amounts on an invoice line: line net amount, line
    #: allowances and charges, and ``ItemPriceExtension``. Unit prices and
    #: quantities are never rounded.
    _line_amount_decimals: int = 2
    #: Decimals of the document level allowances and charges (BG-20 / BG-21).
    _allowance_amount_decimals: int = 2
    #: Decimals of the VAT totals, the VAT breakdown and the document totals.
    _total_amount_decimals: int = 2

    #: Leave ``PrepaidAmount`` (BT-113) out when nothing is prepaid. PINT OM asks
    #: for the prepayment invoice whenever the element is there.
    _omit_zero_prepaid_amount: bool = False

    #: VAT categories written without a rate on lines and in the VAT breakdown.
    #: EN 16931 requires a rate of 0 for category E (BR-E-05); PINT AE and PINT
    #: OM forbid any rate there, so their subclasses add "E".
    _categories_without_rate: frozenset[str] = _NO_RATE
    #: The same for allowances and charges. PINT OM adds "E" here too; PINT AE
    #: requires a rate of 0 on them and leaves this as it is.
    _allowance_categories_without_rate: frozenset[str] = _NO_RATE

    def _get_party_legal_entity_company_id(
        self, party: EN16931Party
    ) -> tuple[str, str | None] | None:
        """Return ``(company_id, scheme_agency_id)`` to emit under PartyLegalEntity, or None.

        When this returns None, ``party.legal_registration_id`` (BT-30 / BT-47)
        is written, if set. ``legal_registration_id_scheme`` becomes ``schemeID``
        whenever the value written is ``legal_registration_id``.

        Opt-in hook (v1.32.0) for country subclasses that must emit a
        party-level ``cac:PartyLegalEntity/cbc:CompanyID`` beyond the base
        ``PartyTaxScheme/CompanyID`` — e.g. PINT AE's trade license number
        (BTAE-11/12/15/16) or PINT-SG's UEN (BT-30/47). Base implementation
        returns ``None`` (no ``CompanyID`` emitted here), so output is
        unchanged for packages that do not override it. *scheme_agency_id*
        becomes the element's ``schemeAgencyID`` attribute when not None.
        A subclass overrides this instead of re-implementing ``_build_party``'s
        element traversal wholesale (see CORE-6).
        """
        return None

    def _get_party_tax_schemes(self, party: EN16931Party) -> list[tuple[str, str]]:
        """Return the ``(company_id, tax_scheme_code)`` pairs to emit as ``cac:PartyTaxScheme``.

        Opt-in hook (v1.37.0) for country subclasses whose party carries a tax
        registration other than, or in addition to, the VAT number. PINT AE, for
        example, identifies a seller that is not VAT-registered by its 10-digit TIN
        under a ``TaxScheme/ID`` of ``TIN`` (IBT-032). Pairs are emitted in the
        order returned, one ``PartyTaxScheme`` each. The base implementation
        returns ``[(party.vat_id, "VAT")]`` when ``vat_id`` is set and ``[]``
        otherwise, so output is unchanged for packages that do not override it.
        """
        if party.vat_id:
            return [(party.vat_id, "VAT")]
        return []

    def _format_unit_price(self, value: Decimal) -> str:
        """Return the net unit price (BT-146) as written in the document.

        EN 16931 sets no limit on its decimals, so it is not rounded. Override
        this for a platform that requires a fixed number of decimals.
        """
        return _fmt_exact(value)

    def serialize(self, invoice: EN16931Invoice) -> bytes:
        root = self._build_root(invoice)
        return self._to_bytes(root)

    def _build_root(self, invoice: EN16931Invoice) -> etree._Element:
        _require_accounting_currency(invoice)
        is_credit_note = (
            invoice.invoice_type_code in self._credit_note_type_codes
            and not self._credit_note_as_invoice
        )
        root_local = "CreditNote" if is_credit_note else "Invoice"
        root_ns = _UBL_CREDIT_NOTE_NS if is_credit_note else _UBL_INVOICE_NS
        nsmap = {None: root_ns, **UBL_NSMAP}
        root = etree.Element(_q(root_ns, root_local), nsmap=nsmap)

        _sub(root, _CBC, "CustomizationID", invoice.profile)
        _sub_opt(root, _CBC, "ProfileID", invoice.business_process)
        _sub(root, _CBC, "ID", invoice.invoice_number)
        # cbc:UUID (BTAE-07, BT-SG-003, ...): a sibling of cbc:ID per the UBL
        # 2.1 Invoice schema sequence (ID -> UUID -> IssueDate), confirmed
        # against the vendored UBL-Invoice-2.1.xsd. Only emitted when set —
        # most EN 16931 profiles do not require it.
        _sub_opt(root, _CBC, "UUID", invoice.document_uuid)
        _sub(root, _CBC, "IssueDate", _date_ubl(invoice.invoice_date))
        # BT-9 (Payment due date): must be a top-level cbc:DueDate per the UBL
        # 2.1 Invoice schema sequence (IssueDate -> IssueTime -> DueDate ->
        # InvoiceTypeCode), confirmed against the vendored UBL-Invoice-2.1.xsd.
        # This is also what BR-CO-25 actually checks (exists(//cbc:DueDate) or
        # exists(//cac:PaymentTerms/cbc:Note)) — the cac:PaymentMeans/
        # cbc:PaymentDueDate emitted below in _build_payment_means is a
        # separate, schema-valid but functionally distinct element that
        # BR-CO-25 does not look at; kept as-is, not a duplicate to remove.
        # The CreditNote schema has no DueDate: there PaymentDueDate carries BT-9.
        if invoice.due_date and not is_credit_note:
            _sub(root, _CBC, "DueDate", _date_ubl(invoice.due_date))
        _sub(
            root,
            _CBC,
            "InvoiceTypeCode" if not is_credit_note else "CreditNoteTypeCode",
            invoice.invoice_type_code,
        )
        _sub_opt(root, _CBC, "Note", invoice.note)
        _sub(root, _CBC, "DocumentCurrencyCode", invoice.currency_code)
        _sub_opt(root, _CBC, "TaxCurrencyCode", invoice.vat_accounting_currency_code)
        _sub_opt(root, _CBC, "BuyerReference", invoice.buyer_reference)

        if invoice.billing_period_start or invoice.billing_period_end:
            period = _sub(root, _CAC, "InvoicePeriod")
            if invoice.billing_period_start:
                _sub(period, _CBC, "StartDate", _date_ubl(invoice.billing_period_start))
            if invoice.billing_period_end:
                _sub(period, _CBC, "EndDate", _date_ubl(invoice.billing_period_end))

        if invoice.purchase_order_reference:
            order_ref = _sub(root, _CAC, "OrderReference")
            _sub(order_ref, _CBC, "ID", invoice.purchase_order_reference)

        if invoice.preceding_invoice_reference:
            billing_ref = _sub(root, _CAC, "BillingReference")
            inv_doc_ref = _sub(billing_ref, _CAC, "InvoiceDocumentReference")
            _sub(inv_doc_ref, _CBC, "ID", invoice.preceding_invoice_reference)
            if invoice.preceding_invoice_date:
                _sub(inv_doc_ref, _CBC, "IssueDate", _date_ubl(invoice.preceding_invoice_date))

        if invoice.contract_reference:
            contract_ref = _sub(root, _CAC, "ContractDocumentReference")
            _sub(contract_ref, _CBC, "ID", invoice.contract_reference)

        if invoice.project_reference:
            # The CreditNote schema has no ProjectReference: BT-11 is then a
            # supporting document with type code 50.
            proj_ref = _sub(
                root, _CAC, "AdditionalDocumentReference" if is_credit_note else "ProjectReference"
            )
            _sub(proj_ref, _CBC, "ID", invoice.project_reference)
            if is_credit_note:
                _sub(proj_ref, _CBC, "DocumentTypeCode", "50")

        self._build_party(root, "AccountingSupplierParty", invoice.seller)
        if invoice.payment_means and invoice.payment_means.creditor_id:
            self._add_creditor_id(root, invoice.payment_means.creditor_id)
        self._build_party(root, "AccountingCustomerParty", invoice.buyer)

        if invoice.delivery_date:
            delivery = _sub(root, _CAC, "Delivery")
            _sub(delivery, _CBC, "ActualDeliveryDate", _date_ubl(invoice.delivery_date))

        if invoice.payment_means or invoice.due_date:
            self._build_payment_means(
                root,
                invoice.payment_means or EN16931PaymentMeans(type_code="1"),
                invoice.due_date,
                invoice.currency_code,
            )

        if invoice.payment_terms:
            pt = _sub(root, _CAC, "PaymentTerms")
            _sub(pt, _CBC, "Note", invoice.payment_terms)

        for ac in invoice.allowances_charges:
            self._build_allowance_charge(root, ac, invoice.currency_code)

        self._build_tax_total(root, invoice)
        self._build_monetary_total(root, invoice)

        line_tag = "CreditNoteLine" if is_credit_note else "InvoiceLine"
        for line in invoice.line_items:
            self._build_line(root, line, invoice.currency_code, line_tag, is_credit_note)

        return root

    @staticmethod
    def _add_creditor_id(root: etree._Element, creditor_id: str) -> None:
        """Add BT-90 as the seller's PartyIdentification with scheme SEPA."""
        party = root.find(f"{_q(_CAC, 'AccountingSupplierParty')}/{_q(_CAC, 'Party')}")
        if party is None:
            return
        before = {
            _q(_CBC, "EndpointID"),
            _q(_CBC, "IndustryClassificationCode"),
            _q(_CAC, "PartyIdentification"),
        }
        position = sum(child.tag in before for child in party)
        identification = etree.Element(_q(_CAC, "PartyIdentification"))
        _sub(identification, _CBC, "ID", creditor_id).set("schemeID", "SEPA")
        party.insert(position, identification)

    def _build_party(self, parent: etree._Element, wrapper: str, party: EN16931Party) -> None:
        # Element order follows the UBL 2.1 PartyType xsd:sequence: EndpointID →
        # PartyIdentification → PartyName → PostalAddress → PartyTaxScheme →
        # PartyLegalEntity → Contact (PartyName is not emitted).
        w = _sub(parent, _CAC, wrapper)
        p = _sub(w, _CAC, "Party")

        if party.electronic_address:
            ep = _sub(p, _CBC, "EndpointID", party.electronic_address)
            if party.electronic_address_scheme:
                ep.set("schemeID", party.electronic_address_scheme)

        for identifier in party.identifiers:
            value = _sub(_sub(p, _CAC, "PartyIdentification"), _CBC, "ID", identifier.id)
            if identifier.scheme_id:
                value.set("schemeID", identifier.scheme_id)
            if identifier.scheme_name:
                value.set("schemeName", identifier.scheme_name)

        self._build_address(p, party.address)

        for company_id, scheme_code in self._get_party_tax_schemes(party):
            pts = _sub(p, _CAC, "PartyTaxScheme")
            _sub(pts, _CBC, "CompanyID", company_id)
            ts = _sub(pts, _CAC, "TaxScheme")
            _sub(ts, _CBC, "ID", scheme_code)

        legal = _sub(p, _CAC, "PartyLegalEntity")
        _sub(legal, _CBC, "RegistrationName", party.name)

        legal_entity_company_id = self._get_party_legal_entity_company_id(party)
        if legal_entity_company_id is None and party.legal_registration_id:
            legal_entity_company_id = (party.legal_registration_id, None)
        if legal_entity_company_id is not None:
            value, scheme_agency_id = legal_entity_company_id
            company_id_el = _sub(legal, _CBC, "CompanyID", value)
            if scheme_agency_id:
                company_id_el.set("schemeAgencyID", scheme_agency_id)
            if party.legal_registration_id_scheme and value == party.legal_registration_id:
                company_id_el.set("schemeID", party.legal_registration_id_scheme)

        if party.contact_name or party.contact_phone or party.contact_email:
            contact = _sub(p, _CAC, "Contact")
            _sub_opt(contact, _CBC, "Name", party.contact_name)
            _sub_opt(contact, _CBC, "Telephone", party.contact_phone)
            _sub_opt(contact, _CBC, "ElectronicMail", party.contact_email)

    def _build_address(self, parent: etree._Element, addr: EN16931Address) -> None:
        a = _sub(parent, _CAC, "PostalAddress")
        _sub(a, _CBC, "StreetName", addr.line_one)
        _sub_opt(a, _CBC, "AdditionalStreetName", addr.line_two)
        _sub(a, _CBC, "CityName", addr.city)
        _sub(a, _CBC, "PostalZone", addr.postcode)
        _sub_opt(a, _CBC, "CountrySubentity", addr.region)
        country = _sub(a, _CAC, "Country")
        _sub(country, _CBC, "IdentificationCode", addr.country_code)

    def _build_payment_means(
        self, parent: etree._Element, pm: EN16931PaymentMeans, due_date: date | None, currency: str
    ) -> None:
        el = _sub(parent, _CAC, "PaymentMeans")
        _sub(el, _CBC, "PaymentMeansCode", pm.type_code)
        if due_date:
            _sub(el, _CBC, "PaymentDueDate", _date_ubl(due_date))
        _sub_opt(el, _CBC, "PaymentID", pm.payment_id)
        if pm.iban:
            fa = _sub(el, _CAC, "PayeeFinancialAccount")
            _sub(fa, _CBC, "ID", pm.iban)
            _sub_opt(fa, _CBC, "Name", pm.account_name)
            if pm.bic:
                fib = _sub(fa, _CAC, "FinancialInstitutionBranch")
                _sub(fib, _CBC, "ID", pm.bic)
        if pm.mandate_reference or pm.debited_account_id:
            mandate = _sub(el, _CAC, "PaymentMandate")
            _sub_opt(mandate, _CBC, "ID", pm.mandate_reference)
            if pm.debited_account_id:
                payer = _sub(mandate, _CAC, "PayerFinancialAccount")
                _sub(payer, _CBC, "ID", pm.debited_account_id)

    def _build_allowance_charge(
        self, parent: etree._Element, ac: EN16931AllowanceCharge, currency: str
    ) -> None:
        on_line = etree.QName(parent).localname in ("InvoiceLine", "CreditNoteLine")
        decimals = self._line_amount_decimals if on_line else self._allowance_amount_decimals
        el = _sub(parent, _CAC, "AllowanceCharge")
        _sub(el, _CBC, "ChargeIndicator", "true" if ac.is_charge else "false")
        _sub_opt(el, _CBC, "AllowanceChargeReasonCode", ac.reason_code)
        _sub_opt(el, _CBC, "AllowanceChargeReason", ac.reason)
        if ac.percentage is not None:
            _sub(el, _CBC, "MultiplierFactorNumeric", _fmt_exact(ac.percentage))
        amt = _sub(el, _CBC, "Amount", _fmt(ac.amount, decimals=decimals))
        amt.set("currencyID", currency)
        if ac.base_amount is not None:
            base = _sub(el, _CBC, "BaseAmount", _fmt(ac.base_amount, decimals=decimals))
            base.set("currencyID", currency)
        tc = _sub(el, _CAC, "TaxCategory")
        _sub(tc, _CBC, "ID", ac.tax_category)
        _sub_rate(
            tc,
            _CBC,
            "Percent",
            ac.tax_category,
            ac.tax_rate,
            self._allowance_categories_without_rate,
        )
        ts = _sub(tc, _CAC, "TaxScheme")
        _sub(ts, _CBC, "ID", "VAT")

    def _build_tax_total(self, parent: etree._Element, invoice: EN16931Invoice) -> None:
        decimals = self._total_amount_decimals
        tt = _sub(parent, _CAC, "TaxTotal")
        ta = _sub(tt, _CBC, "TaxAmount", _fmt_vat(invoice.tax_total, decimals))
        ta.set("currencyID", invoice.currency_code)
        for tl in invoice.tax_lines:
            sub = _sub(tt, _CAC, "TaxSubtotal")
            taxable = _sub(sub, _CBC, "TaxableAmount", _fmt(tl.taxable_amount, decimals=decimals))
            taxable.set("currencyID", invoice.currency_code)
            tvat = _sub(sub, _CBC, "TaxAmount", _fmt_vat(tl.tax_amount, decimals))
            tvat.set("currencyID", invoice.currency_code)
            cat = _sub(sub, _CAC, "TaxCategory")
            _sub(cat, _CBC, "ID", tl.category)
            _sub_rate(cat, _CBC, "Percent", tl.category, tl.rate, self._categories_without_rate)
            _sub_opt(cat, _CBC, "TaxExemptionReasonCode", tl.exemption_reason_code)
            _sub_opt(cat, _CBC, "TaxExemptionReason", tl.exemption_reason)
            ts = _sub(cat, _CAC, "TaxScheme")
            _sub(ts, _CBC, "ID", "VAT")

        if invoice.tax_total_in_accounting_currency is not None:
            accounting = _sub(parent, _CAC, "TaxTotal")
            amount = _sub(
                accounting,
                _CBC,
                "TaxAmount",
                _fmt_vat(invoice.tax_total_in_accounting_currency, decimals),
            )
            amount.set("currencyID", invoice.vat_accounting_currency_code or "")

    def _build_monetary_total(self, parent: etree._Element, invoice: EN16931Invoice) -> None:
        mt = _sub(parent, _CAC, "LegalMonetaryTotal")
        for tag, value in [
            ("LineExtensionAmount", invoice.sum_of_line_net_amounts),
            ("TaxExclusiveAmount", invoice.tax_exclusive_amount),
            ("TaxInclusiveAmount", invoice.tax_inclusive_amount),
            ("AllowanceTotalAmount", invoice.allowances_total),
            ("ChargeTotalAmount", invoice.charges_total),
            ("PrepaidAmount", invoice.prepaid_amount),
            ("PayableRoundingAmount", invoice.rounding_amount),
            ("PayableAmount", invoice.amount_due),
        ]:
            if tag == "PrepaidAmount" and not value and self._omit_zero_prepaid_amount:
                continue
            el = _sub(mt, _CBC, tag, _fmt(value, decimals=self._total_amount_decimals))
            el.set("currencyID", invoice.currency_code)

    def _build_line(
        self,
        parent: etree._Element,
        line: EN16931LineItem,
        currency: str,
        line_tag: str,
        is_credit_note: bool,
    ) -> None:
        el = _sub(parent, _CAC, line_tag)
        _sub(el, _CBC, "ID", line.line_id)
        qty_tag = "CreditedQuantity" if is_credit_note else "InvoicedQuantity"
        qty = _sub(el, _CBC, qty_tag, format(line.quantity, "f"))
        qty.set("unitCode", line.unit_code)
        net = _fmt(line.line_net_amount, decimals=self._line_amount_decimals)
        ext = _sub(el, _CBC, "LineExtensionAmount", net)
        ext.set("currencyID", currency)
        _sub_opt(el, _CBC, "AccountingCost", line.buyer_accounting_reference)

        for ac in line.line_allowances:
            self._build_allowance_charge(el, ac, currency)

        item = _sub(el, _CAC, "Item")
        _sub_opt(item, _CBC, "Description", line.description)
        _sub(item, _CBC, "Name", line.name)
        if line.seller_article_id:
            sid = _sub(item, _CAC, "SellersItemIdentification")
            _sub(sid, _CBC, "ID", line.seller_article_id)
        if line.buyer_article_id:
            bid = _sub(item, _CAC, "BuyersItemIdentification")
            _sub(bid, _CBC, "ID", line.buyer_article_id)
        if line.standard_article_id:
            std = _sub(item, _CAC, "StandardItemIdentification")
            sid_el = _sub(std, _CBC, "ID", line.standard_article_id)
            if line.standard_article_id_scheme:
                sid_el.set("schemeID", line.standard_article_id_scheme)
        cls_tax = _sub(item, _CAC, "ClassifiedTaxCategory")
        _sub(cls_tax, _CBC, "ID", line.tax_category)
        _sub_rate(
            cls_tax,
            _CBC,
            "Percent",
            line.tax_category,
            line.tax_rate,
            self._categories_without_rate,
        )
        ts = _sub(cls_tax, _CAC, "TaxScheme")
        _sub(ts, _CBC, "ID", "VAT")

        price = _sub(el, _CAC, "Price")
        pa = _sub(price, _CBC, "PriceAmount", self._format_unit_price(line.unit_price))
        pa.set("currencyID", currency)
        if line.unit_price_base_quantity != Decimal("1"):
            bq = _sub(price, _CBC, "BaseQuantity", format(line.unit_price_base_quantity, "f"))
            bq.set("unitCode", line.unit_code)

        if self._emit_item_price_extension:
            self._build_item_price_extension(el, line, currency)

    def _build_item_price_extension(
        self, el: etree._Element, line: EN16931LineItem, currency: str
    ) -> None:
        """Emit cac:ItemPriceExtension as a sibling of cac:Price (BTAE-10/BTAE-08).

        Placement and semantics confirmed against
        mcp-einvoicing-ae/specs/pint-ae/trn-invoice/example/Standard tax
        invoice.xml: cbc:Amount (BTAE-10, "Invoice line Amount payable") is
        the line net amount plus the line VAT amount; cac:TaxTotal/
        cbc:TaxAmount (BTAE-08) is the line VAT amount, both derived from
        fields EN16931LineItem already carries (line_net_amount, tax_rate).
        """
        vat_amount = line.line_net_amount * line.tax_rate / Decimal("100")
        payable_amount = line.line_net_amount + vat_amount

        ipe = _sub(el, _CAC, "ItemPriceExtension")
        decimals = self._line_amount_decimals
        amt = _sub(ipe, _CBC, "Amount", _fmt(payable_amount, decimals=decimals))
        amt.set("currencyID", currency)
        tax_total = _sub(ipe, _CAC, "TaxTotal")
        tax_amt = _sub(tax_total, _CBC, "TaxAmount", _fmt_vat(vat_amount, decimals))
        tax_amt.set("currencyID", currency)

    @staticmethod
    def _to_bytes(root: etree._Element, pretty_print: bool = True) -> bytes:
        return etree.tostring(
            root,
            xml_declaration=True,
            encoding="UTF-8",
            pretty_print=pretty_print,
        )


# ---------------------------------------------------------------------------
# UBL 2.1 Parser
# ---------------------------------------------------------------------------


class EN16931UBLParser:
    """Parse UBL 2.1 Invoice or CreditNote XML into an :class:`EN16931Invoice`.

    Only the EN 16931 core field set is extracted. National extensions are
    silently ignored; country parsers subclass this and add extraction of
    national fields.
    """

    def parse(self, xml_bytes: bytes) -> EN16931Invoice:
        root = safe_fromstring(xml_bytes)
        return self._extract(root)

    def _extract(self, root: etree._Element) -> EN16931Invoice:
        local = etree.QName(root.tag).localname
        is_credit_note = local == "CreditNote"

        def txt(el: etree._Element | None) -> str | None:
            return el.text.strip() if el is not None and el.text else None

        def find(xpath: str) -> etree._Element | None:
            results = root.xpath(xpath, namespaces={"cbc": _CBC, "cac": _CAC})
            return results[0] if results else None  # type: ignore[return-value]

        def findall(xpath: str) -> list[etree._Element]:
            return root.xpath(xpath, namespaces={"cbc": _CBC, "cac": _CAC})  # type: ignore[return-value]

        def get_text(xpath: str) -> str | None:
            return txt(find(xpath))

        def get_decimal(xpath: str, default: Decimal = Decimal("0")) -> Decimal:
            v = get_text(xpath)
            return Decimal(v) if v else default

        profile = get_text("cbc:CustomizationID") or ""
        business_process = get_text("cbc:ProfileID")
        invoice_number = get_text("cbc:ID") or ""
        issue_date_str = get_text("cbc:IssueDate")
        if not issue_date_str:
            raise ValueError("The document has no issue date (BT-2, cbc:IssueDate).")
        issue_date = date.fromisoformat(issue_date_str)
        type_code = (
            get_text("cbc:InvoiceTypeCode")
            or get_text("cbc:CreditNoteTypeCode")
            or ("381" if is_credit_note else "380")
        )
        currency = get_text("cbc:DocumentCurrencyCode") or "EUR"
        accounting_currency = get_text("cbc:TaxCurrencyCode")

        seller = self._parse_party(find("cac:AccountingSupplierParty/cac:Party"))
        buyer = self._parse_party(find("cac:AccountingCustomerParty/cac:Party"))

        # BT-111 is a TaxTotal of its own, in the accounting currency.
        tax_totals = []
        accounting_total: Decimal | None = None
        for total in findall("cac:TaxTotal"):
            amount = total.find(_q(_CBC, "TaxAmount"))
            total_currency = amount.get("currencyID") if amount is not None else None
            if accounting_currency and total_currency == accounting_currency != currency:
                accounting_total = Decimal(txt(amount) or "0")
            else:
                tax_totals.append(total)
        tax_lines = [
            self._parse_tax_subtotal(s)
            for total in tax_totals
            for s in total.findall(_q(_CAC, "TaxSubtotal"))
        ]

        mt_prefix = "cac:LegalMonetaryTotal"
        sum_lines = get_decimal(f"{mt_prefix}/cbc:LineExtensionAmount")
        tax_excl = get_decimal(f"{mt_prefix}/cbc:TaxExclusiveAmount")
        tax_incl = get_decimal(f"{mt_prefix}/cbc:TaxInclusiveAmount")
        allowances_total = get_decimal(f"{mt_prefix}/cbc:AllowanceTotalAmount")
        charges_total = get_decimal(f"{mt_prefix}/cbc:ChargeTotalAmount")
        prepaid = get_decimal(f"{mt_prefix}/cbc:PrepaidAmount")
        rounding = get_decimal(f"{mt_prefix}/cbc:PayableRoundingAmount")
        amount_due = get_decimal(f"{mt_prefix}/cbc:PayableAmount")
        tax_total = (
            Decimal(txt(tax_totals[0].find(_q(_CBC, "TaxAmount"))) or "0")
            if tax_totals
            else Decimal("0")
        )

        line_tag = "cac:CreditNoteLine" if is_credit_note else "cac:InvoiceLine"
        line_items = [self._parse_line(le, is_credit_note) for le in findall(line_tag)]

        payment_means = None
        pm_el = find("cac:PaymentMeans")
        if pm_el is not None:
            payment_means = self._parse_payment_means(pm_el)
            # BT-90 belongs to the payee when there is one, otherwise to the seller.
            identifier = "cac:PartyIdentification/cbc:ID[@schemeID='SEPA']"
            payment_means.creditor_id = get_text(f"cac:PayeeParty/{identifier}") or get_text(
                f"cac:AccountingSupplierParty/cac:Party/{identifier}"
            )

        billing_start: date | None = None
        billing_end: date | None = None
        period_el = find("cac:InvoicePeriod")
        if period_el is not None:
            s = txt(period_el.find(_q(_CBC, "StartDate")))
            e = txt(period_el.find(_q(_CBC, "EndDate")))
            if s:
                billing_start = date.fromisoformat(s)
            if e:
                billing_end = date.fromisoformat(e)

        preceding_ref = get_text("cac:BillingReference/cac:InvoiceDocumentReference/cbc:ID")
        preceding_date_str = get_text(
            "cac:BillingReference/cac:InvoiceDocumentReference/cbc:IssueDate"
        )
        preceding_date: date | None = (
            date.fromisoformat(preceding_date_str) if preceding_date_str else None
        )
        delivery_date_str = get_text("cac:Delivery/cbc:ActualDeliveryDate")
        delivery_date: date | None = (
            date.fromisoformat(delivery_date_str) if delivery_date_str else None
        )
        # BT-9: prefer the standard top-level cbc:DueDate (what BR-CO-25 and
        # every conformant Peppol/EN16931 producer actually emit). Fall back
        # to cac:PaymentMeans/cbc:PaymentDueDate for documents produced by
        # this serializer before the 1.18.1 fix (still emitted there too, for
        # exactly this backward-compatibility reason).
        due_date_str = get_text("cbc:DueDate") or get_text("cac:PaymentMeans/cbc:PaymentDueDate")
        due_date: date | None = date.fromisoformat(due_date_str) if due_date_str else None

        allowances_charges = [
            self._parse_allowance_charge(ac_el) for ac_el in findall("cac:AllowanceCharge")
        ]

        return EN16931Invoice(
            profile=profile,
            business_process=business_process,
            invoice_number=invoice_number,
            invoice_date=issue_date,
            invoice_type_code=type_code,
            currency_code=currency,
            vat_accounting_currency_code=accounting_currency,
            note=get_text("cbc:Note"),
            buyer_reference=get_text("cbc:BuyerReference"),
            purchase_order_reference=get_text("cac:OrderReference/cbc:ID"),
            contract_reference=get_text("cac:ContractDocumentReference/cbc:ID"),
            project_reference=get_text("cac:ProjectReference/cbc:ID")
            or get_text("cac:AdditionalDocumentReference[cbc:DocumentTypeCode='50']/cbc:ID"),
            billing_period_start=billing_start,
            billing_period_end=billing_end,
            delivery_date=delivery_date,
            seller=seller,
            buyer=buyer,
            sum_of_line_net_amounts=sum_lines,
            allowances_total=allowances_total,
            charges_total=charges_total,
            tax_exclusive_amount=tax_excl,
            tax_total=tax_total,
            tax_total_in_accounting_currency=accounting_total,
            tax_inclusive_amount=tax_incl,
            prepaid_amount=prepaid,
            rounding_amount=rounding,
            amount_due=amount_due,
            tax_lines=tax_lines,
            allowances_charges=allowances_charges,
            payment_means=payment_means,
            payment_terms=get_text("cac:PaymentTerms/cbc:Note"),
            due_date=due_date,
            line_items=line_items,
            preceding_invoice_reference=preceding_ref,
            preceding_invoice_date=preceding_date,
        )

    def _parse_party(self, el: etree._Element | None) -> EN16931Party:
        if el is None:
            return EN16931Party(
                name="",
                address=EN16931Address(line_one="", city="", postcode="", country_code="XX"),
            )

        def txt(tag_el: etree._Element | None) -> str | None:
            return tag_el.text.strip() if tag_el is not None and tag_el.text else None

        name = txt(el.find(".//" + _q(_CBC, "RegistrationName")))
        # Other CompanyID elements hold the legal registration (BT-30) or another
        # tax registration (BT-32), never the VAT number.
        vat_id = None
        for registration in el.findall(_q(_CAC, "PartyTaxScheme")):
            code = txt(registration.find(f"{_q(_CAC, 'TaxScheme')}/{_q(_CBC, 'ID')}"))
            if code and code.upper() == "VAT":
                vat_id = txt(registration.find(_q(_CBC, "CompanyID")))
                break
        legal_el = el.find(f"{_q(_CAC, 'PartyLegalEntity')}/{_q(_CBC, 'CompanyID')}")
        legal_id = txt(legal_el) or None
        legal_scheme = legal_el.get("schemeID") if legal_el is not None and legal_id else None
        identifiers = [
            EN16931PartyIdentifier(
                id=value,
                scheme_id=element.get("schemeID"),
                scheme_name=element.get("schemeName"),
            )
            for element in el.findall(f"{_q(_CAC, 'PartyIdentification')}/{_q(_CBC, 'ID')}")
            # Scheme SEPA is BT-90, read into the payment means.
            if (value := txt(element)) and element.get("schemeID") != "SEPA"
        ]
        ep_el = el.find(_q(_CBC, "EndpointID"))
        endpoint = txt(ep_el)
        scheme = ep_el.get("schemeID") if ep_el is not None else None

        addr_el = el.find(".//" + _q(_CAC, "PostalAddress"))
        address = self._parse_address(addr_el)

        contact_el = el.find(_q(_CAC, "Contact"))
        contact_name = contact_phone = contact_email = None
        if contact_el is not None:
            contact_name = txt(contact_el.find(_q(_CBC, "Name")))
            contact_phone = txt(contact_el.find(_q(_CBC, "Telephone")))
            contact_email = txt(contact_el.find(_q(_CBC, "ElectronicMail")))

        return EN16931Party(
            name=name or "",
            address=address,
            vat_id=vat_id,
            electronic_address=endpoint,
            electronic_address_scheme=scheme,
            contact_name=contact_name,
            contact_phone=contact_phone,
            contact_email=contact_email,
            legal_registration_id=legal_id,
            legal_registration_id_scheme=legal_scheme or None,
            identifiers=identifiers,
        )

    def _parse_address(self, el: etree._Element | None) -> EN16931Address:
        if el is None:
            return EN16931Address(line_one="", city="", postcode="", country_code="XX")

        def txt(tag_el: etree._Element | None) -> str | None:
            return tag_el.text.strip() if tag_el is not None and tag_el.text else None

        return EN16931Address(
            line_one=txt(el.find(_q(_CBC, "StreetName"))) or "",
            line_two=txt(el.find(_q(_CBC, "AdditionalStreetName"))),
            city=txt(el.find(_q(_CBC, "CityName"))) or "",
            postcode=txt(el.find(_q(_CBC, "PostalZone"))) or "",
            region=txt(el.find(_q(_CBC, "CountrySubentity"))),
            country_code=txt(el.find(".//" + _q(_CBC, "IdentificationCode"))) or "XX",
        )

    def _parse_tax_subtotal(self, el: etree._Element) -> EN16931Tax:
        def txt(tag: str) -> str | None:
            found = el.find(".//" + _q(_CBC, tag))
            return found.text.strip() if found is not None and found.text else None

        def amount(tag: str) -> Decimal:
            found = el.find(_q(_CBC, tag))
            if found is not None and found.text:
                return Decimal(found.text.strip())
            return Decimal("0")

        return EN16931Tax(
            category=txt("ID") or "S",
            rate=Decimal(txt("Percent") or "0"),
            taxable_amount=amount("TaxableAmount"),
            tax_amount=amount("TaxAmount"),
            exemption_reason=txt("TaxExemptionReason"),
            exemption_reason_code=txt("TaxExemptionReasonCode"),
        )

    def _parse_payment_means(self, el: etree._Element) -> EN16931PaymentMeans:
        def txt(tag: str) -> str | None:
            found = el.find(_q(_CBC, tag))
            return found.text.strip() if found is not None and found.text else None

        fa = el.find(_q(_CAC, "PayeeFinancialAccount"))
        iban = None
        bic = None
        account_name = None
        if fa is not None:
            iban_el = fa.find(_q(_CBC, "ID"))
            iban = iban_el.text.strip() if iban_el is not None and iban_el.text else None
            name_el = fa.find(_q(_CBC, "Name"))
            account_name = name_el.text.strip() if name_el is not None and name_el.text else None
            fib = fa.find(_q(_CAC, "FinancialInstitutionBranch"))
            if fib is not None:
                bic_el = fib.find(_q(_CBC, "ID"))
                bic = bic_el.text.strip() if bic_el is not None and bic_el.text else None

        mandate_ref = None
        debited_account_id = None
        mandate_el = el.find(_q(_CAC, "PaymentMandate"))
        if mandate_el is not None:
            id_el = mandate_el.find(_q(_CBC, "ID"))
            mandate_ref = id_el.text.strip() if id_el is not None and id_el.text else None
            payer_el = mandate_el.find(_q(_CAC, "PayerFinancialAccount"))
            if payer_el is not None:
                pid = payer_el.find(_q(_CBC, "ID"))
                debited_account_id = pid.text.strip() if pid is not None and pid.text else None

        return EN16931PaymentMeans(
            type_code=txt("PaymentMeansCode") or "30",
            payment_id=txt("PaymentID"),
            iban=iban,
            bic=bic,
            account_name=account_name,
            mandate_reference=mandate_ref,
            debited_account_id=debited_account_id,
        )

    def _parse_allowance_charge(self, el: etree._Element) -> EN16931AllowanceCharge:
        def txt(tag: str) -> str | None:
            found = el.find(_q(_CBC, tag))
            return found.text.strip() if found is not None and found.text else None

        is_charge = (txt("ChargeIndicator") or "false").lower() == "true"
        amount_el = el.find(_q(_CBC, "Amount"))
        amount = Decimal(amount_el.text or "0") if amount_el is not None else Decimal("0")
        base_el = el.find(_q(_CBC, "BaseAmount"))
        base_amount = Decimal(base_el.text or "0") if base_el is not None else None
        pct_el = el.find(_q(_CBC, "MultiplierFactorNumeric"))
        percentage = Decimal(pct_el.text or "0") if pct_el is not None else None
        tc = el.find(".//" + _q(_CBC, "ID"))
        tax_category = tc.text.strip() if tc is not None and tc.text else "S"
        tp_el = el.find(".//" + _q(_CBC, "Percent"))
        tax_rate = Decimal(tp_el.text or "0") if tp_el is not None else Decimal("0")

        return EN16931AllowanceCharge(
            is_charge=is_charge,
            amount=amount,
            base_amount=base_amount,
            percentage=percentage,
            reason=txt("AllowanceChargeReason"),
            reason_code=txt("AllowanceChargeReasonCode"),
            tax_category=tax_category,
            tax_rate=tax_rate,
        )

    def _parse_line(self, el: etree._Element, is_credit_note: bool) -> EN16931LineItem:
        def txt(tag: str) -> str | None:
            found = el.find(_q(_CBC, tag))
            return found.text.strip() if found is not None and found.text else None

        def txt_nested(xpath: str) -> str | None:
            results = el.xpath(xpath, namespaces={"cbc": _CBC, "cac": _CAC})
            if results and results[0].text:
                return results[0].text.strip()
            return None

        qty_tag = "CreditedQuantity" if is_credit_note else "InvoicedQuantity"
        qty_el = el.find(_q(_CBC, qty_tag))
        quantity = Decimal(qty_el.text or "1") if qty_el is not None else Decimal("1")
        unit_code = qty_el.get("unitCode", "C62") if qty_el is not None else "C62"

        ext_el = el.find(_q(_CBC, "LineExtensionAmount"))
        line_net = Decimal(ext_el.text or "0") if ext_el is not None else Decimal("0")

        price_el = el.find(_q(_CAC, "Price"))
        unit_price = Decimal("0")
        unit_price_base = Decimal("1")
        if price_el is not None:
            pa = price_el.find(_q(_CBC, "PriceAmount"))
            unit_price = Decimal(pa.text or "0") if pa is not None else Decimal("0")
            bq = price_el.find(_q(_CBC, "BaseQuantity"))
            if bq is not None:
                unit_price_base = Decimal(bq.text or "1")

        item_el = el.find(_q(_CAC, "Item"))
        name = ""
        description = None
        seller_id = buyer_id = std_id = std_scheme = None
        tax_category = "S"
        tax_rate = Decimal("0")
        if item_el is not None:
            n = item_el.find(_q(_CBC, "Name"))
            name = n.text.strip() if n is not None and n.text else ""
            d = item_el.find(_q(_CBC, "Description"))
            description = d.text.strip() if d is not None and d.text else None
            s_id = item_el.find(_q(_CAC, "SellersItemIdentification"))
            if s_id is not None:
                id_el = s_id.find(_q(_CBC, "ID"))
                seller_id = id_el.text.strip() if id_el is not None and id_el.text else None
            b_id = item_el.find(_q(_CAC, "BuyersItemIdentification"))
            if b_id is not None:
                id_el = b_id.find(_q(_CBC, "ID"))
                buyer_id = id_el.text.strip() if id_el is not None and id_el.text else None
            std = item_el.find(_q(_CAC, "StandardItemIdentification"))
            if std is not None:
                id_el = std.find(_q(_CBC, "ID"))
                if id_el is not None:
                    std_id = id_el.text.strip() if id_el.text else None
                    std_scheme = id_el.get("schemeID")
            cls_tax = item_el.find(_q(_CAC, "ClassifiedTaxCategory"))
            if cls_tax is not None:
                cat_el = cls_tax.find(_q(_CBC, "ID"))
                tax_category = cat_el.text.strip() if cat_el is not None and cat_el.text else "S"
                pct = cls_tax.find(_q(_CBC, "Percent"))
                tax_rate = Decimal(pct.text or "0") if pct is not None else Decimal("0")

        line_allowances = [
            self._parse_allowance_charge(ac_el) for ac_el in el.findall(_q(_CAC, "AllowanceCharge"))
        ]

        return EN16931LineItem(
            line_id=txt("ID") or "1",
            name=name,
            description=description,
            quantity=quantity,
            unit_code=unit_code,
            unit_price=unit_price,
            unit_price_base_quantity=unit_price_base,
            line_net_amount=line_net,
            tax_category=tax_category,
            tax_rate=tax_rate,
            buyer_accounting_reference=txt("AccountingCost"),
            seller_article_id=seller_id,
            buyer_article_id=buyer_id,
            standard_article_id=std_id,
            standard_article_id_scheme=std_scheme,
            line_allowances=line_allowances,
        )


# ---------------------------------------------------------------------------
# CII Serialiser
# ---------------------------------------------------------------------------


class EN16931CIISerializer:
    """Serialise an :class:`EN16931Invoice` to CII UN/CEFACT XML bytes.

    Produces a ``<rsm:CrossIndustryInvoice>`` document (CII namespace version
    100), as used by ZUGFeRD 2.x and Factur-X 1.x profiles.

    Every amount is in the invoice currency (BT-5). Only ``TaxTotalAmount``
    carries ``currencyID``: rule CII-DT-031 forbids it on any other amount.

    Usage::

        xml_bytes = EN16931CIISerializer().serialize(invoice)
    """

    def _format_unit_price(self, value: Decimal) -> str:
        """Return the net unit price (BT-146) as written in the document.

        EN 16931 sets no limit on its decimals, so it is not rounded. Override
        this for a platform that requires a fixed number of decimals.
        """
        return _fmt_exact(value)

    def serialize(self, invoice: EN16931Invoice) -> bytes:
        root = self._build_root(invoice)
        return self._to_bytes(root)

    def _build_root(self, invoice: EN16931Invoice) -> etree._Element:
        _require_accounting_currency(invoice)
        root = etree.Element(_q(_RSM, "CrossIndustryInvoice"), nsmap=CII_NSMAP)

        # ExchangedDocumentContext — business process (BT-23) + profile URN (BT-24)
        ctx = _sub(root, _RSM, "ExchangedDocumentContext")
        if invoice.business_process:
            bp = _sub(ctx, _RAM, "BusinessProcessSpecifiedDocumentContextParameter")
            _sub(bp, _RAM, "ID", invoice.business_process)
        guideline = _sub(ctx, _RAM, "GuidelineSpecifiedDocumentContextParameter")
        _sub(guideline, _RAM, "ID", invoice.profile)

        # ExchangedDocument — invoice header
        doc = _sub(root, _RSM, "ExchangedDocument")
        _sub(doc, _RAM, "ID", invoice.invoice_number)
        _sub(doc, _RAM, "TypeCode", invoice.invoice_type_code)
        idt = _sub(doc, _RAM, "IssueDateTime")
        dt_str = _sub(idt, _UDT, "DateTimeString", _date_cii(invoice.invoice_date))
        dt_str.set("format", "102")
        if invoice.note:
            note_el = _sub(doc, _RAM, "IncludedNote")
            _sub(note_el, _RAM, "Content", invoice.note)

        # SupplyChainTradeTransaction
        txn = _sub(root, _RSM, "SupplyChainTradeTransaction")

        # Line items
        for line in invoice.line_items:
            self._build_line(txn, line, invoice.currency_code)

        # ApplicableHeaderTradeAgreement
        agreement = _sub(txn, _RAM, "ApplicableHeaderTradeAgreement")
        _sub_opt(agreement, _RAM, "BuyerReference", invoice.buyer_reference)
        self._build_party_cii(agreement, "SellerTradeParty", invoice.seller)
        self._build_party_cii(agreement, "BuyerTradeParty", invoice.buyer)
        if invoice.purchase_order_reference:
            order = _sub(agreement, _RAM, "BuyerOrderReferencedDocument")
            _sub(order, _RAM, "IssuerAssignedID", invoice.purchase_order_reference)
        if invoice.contract_reference:
            contract = _sub(agreement, _RAM, "ContractReferencedDocument")
            _sub(contract, _RAM, "IssuerAssignedID", invoice.contract_reference)
        if invoice.project_reference:
            proj = _sub(agreement, _RAM, "SpecifiedProcuringProject")
            _sub(proj, _RAM, "ID", invoice.project_reference)
            # The schema requires a name; EN 16931 has no term for it.
            _sub(proj, _RAM, "Name", "Project reference")

        # ApplicableHeaderTradeDelivery
        delivery = _sub(txn, _RAM, "ApplicableHeaderTradeDelivery")
        if invoice.delivery_date:
            evt = _sub(delivery, _RAM, "ActualDeliverySupplyChainEvent")
            _sub_date_cii(evt, "OccurrenceDateTime", invoice.delivery_date)

        # ApplicableHeaderTradeSettlement
        settlement = _sub(txn, _RAM, "ApplicableHeaderTradeSettlement")
        mandate_reference = None
        if invoice.payment_means:
            mandate_reference = invoice.payment_means.mandate_reference
            _sub_opt(settlement, _RAM, "CreditorReferenceID", invoice.payment_means.creditor_id)
            _sub_opt(settlement, _RAM, "PaymentReference", invoice.payment_means.payment_id)
        _sub_opt(settlement, _RAM, "TaxCurrencyCode", invoice.vat_accounting_currency_code)
        _sub(settlement, _RAM, "InvoiceCurrencyCode", invoice.currency_code)

        if invoice.payment_means:
            self._build_payment_means_cii(settlement, invoice.payment_means)

        for tl in invoice.tax_lines:
            self._build_tax_cii(settlement, tl)

        if invoice.billing_period_start or invoice.billing_period_end:
            period = _sub(settlement, _RAM, "BillingSpecifiedPeriod")
            if invoice.billing_period_start:
                _sub_date_cii(period, "StartDateTime", invoice.billing_period_start)
            if invoice.billing_period_end:
                _sub_date_cii(period, "EndDateTime", invoice.billing_period_end)

        for ac in invoice.allowances_charges:
            self._build_allowance_charge_cii(settlement, ac, invoice.currency_code)

        if invoice.payment_terms or invoice.due_date or mandate_reference:
            pt = _sub(settlement, _RAM, "SpecifiedTradePaymentTerms")
            _sub_opt(pt, _RAM, "Description", invoice.payment_terms)
            if invoice.due_date:
                _sub_date_cii(pt, "DueDateDateTime", invoice.due_date)
            _sub_opt(pt, _RAM, "DirectDebitMandateID", mandate_reference)

        self._build_monetary_summary(settlement, invoice)

        if invoice.preceding_invoice_reference:
            prec = _sub(settlement, _RAM, "InvoiceReferencedDocument")
            _sub(prec, _RAM, "IssuerAssignedID", invoice.preceding_invoice_reference)
            if invoice.preceding_invoice_date:
                _sub_date_cii(prec, "FormattedIssueDateTime", invoice.preceding_invoice_date, _QDT)
        return root

    def _build_party_cii(self, parent: etree._Element, tag: str, party: EN16931Party) -> None:
        p = _sub(parent, _RAM, tag)
        # The schema puts every ID before the first GlobalID, which needs a scheme.
        for identifier in sorted(party.identifiers, key=lambda i: i.scheme_id is not None):
            local = "GlobalID" if identifier.scheme_id else "ID"
            value = _sub(p, _RAM, local, identifier.id)
            if identifier.scheme_id:
                value.set("schemeID", identifier.scheme_id)
            if identifier.scheme_name:
                value.set("schemeName", identifier.scheme_name)
        _sub(p, _RAM, "Name", party.name)
        if party.legal_registration_id:
            organization = _sub(p, _RAM, "SpecifiedLegalOrganization")
            legal_id = _sub(organization, _RAM, "ID", party.legal_registration_id)
            if party.legal_registration_id_scheme:
                legal_id.set("schemeID", party.legal_registration_id_scheme)
        if party.contact_name or party.contact_phone or party.contact_email:
            contact = _sub(p, _RAM, "DefinedTradeContact")
            _sub_opt(contact, _RAM, "PersonName", party.contact_name)
            if party.contact_phone:
                ph = _sub(contact, _RAM, "TelephoneUniversalCommunication")
                _sub(ph, _RAM, "CompleteNumber", party.contact_phone)
            if party.contact_email:
                em = _sub(contact, _RAM, "EmailURIUniversalCommunication")
                _sub(em, _RAM, "URIID", party.contact_email)

        addr = party.address
        postal = _sub(p, _RAM, "PostalTradeAddress")
        _sub(postal, _RAM, "PostcodeCode", addr.postcode)
        _sub(postal, _RAM, "LineOne", addr.line_one)
        _sub_opt(postal, _RAM, "LineTwo", addr.line_two)
        _sub(postal, _RAM, "CityName", addr.city)
        _sub(postal, _RAM, "CountryID", addr.country_code)
        _sub_opt(postal, _RAM, "CountrySubDivisionName", addr.region)

        if party.electronic_address:
            ep = _sub(p, _RAM, "URIUniversalCommunication")
            uri = _sub(ep, _RAM, "URIID", party.electronic_address)
            if party.electronic_address_scheme:
                uri.set("schemeID", party.electronic_address_scheme)
        if party.vat_id:
            tax_reg = _sub(p, _RAM, "SpecifiedTaxRegistration")
            id_el = _sub(tax_reg, _RAM, "ID", party.vat_id)
            id_el.set("schemeID", "VA")

    def _build_payment_means_cii(self, parent: etree._Element, pm: EN16931PaymentMeans) -> None:
        el = _sub(parent, _RAM, "SpecifiedTradeSettlementPaymentMeans")
        _sub(el, _RAM, "TypeCode", pm.type_code)
        if pm.debited_account_id:
            debtor = _sub(el, _RAM, "PayerPartyDebtorFinancialAccount")
            _sub(debtor, _RAM, "IBANID", pm.debited_account_id)
        if pm.iban:
            acc = _sub(el, _RAM, "PayeePartyCreditorFinancialAccount")
            _sub(acc, _RAM, "IBANID", pm.iban)
            if pm.account_name:
                _sub(acc, _RAM, "AccountName", pm.account_name)
        if pm.bic:
            fi = _sub(el, _RAM, "PayeeSpecifiedCreditorFinancialInstitution")
            _sub(fi, _RAM, "BICID", pm.bic)

    def _build_tax_cii(self, parent: etree._Element, tl: EN16931Tax) -> None:
        tax = _sub(parent, _RAM, "ApplicableTradeTax")
        _sub(tax, _RAM, "CalculatedAmount", _fmt_vat(tl.tax_amount))
        _sub(tax, _RAM, "TypeCode", "VAT")
        _sub_opt(tax, _RAM, "ExemptionReason", tl.exemption_reason)
        _sub(tax, _RAM, "BasisAmount", _fmt(tl.taxable_amount))
        _sub(tax, _RAM, "CategoryCode", tl.category)
        _sub_opt(tax, _RAM, "ExemptionReasonCode", tl.exemption_reason_code)
        _sub_rate(tax, _RAM, "RateApplicablePercent", tl.category, tl.rate)

    def _build_allowance_charge_cii(
        self, parent: etree._Element, ac: EN16931AllowanceCharge, currency: str
    ) -> None:
        el = _sub(parent, _RAM, "SpecifiedTradeAllowanceCharge")
        indicator = _sub(el, _RAM, "ChargeIndicator")
        _sub(indicator, _UDT, "Indicator", "true" if ac.is_charge else "false")
        if ac.percentage is not None:
            _sub(el, _RAM, "CalculationPercent", _fmt_exact(ac.percentage))
        if ac.base_amount is not None:
            _sub(el, _RAM, "BasisAmount", _fmt(ac.base_amount))
        _sub(el, _RAM, "ActualAmount", _fmt(ac.amount))
        _sub_opt(el, _RAM, "ReasonCode", ac.reason_code)
        _sub_opt(el, _RAM, "Reason", ac.reason)
        tc = _sub(el, _RAM, "CategoryTradeTax")
        _sub(tc, _RAM, "TypeCode", "VAT")
        _sub(tc, _RAM, "CategoryCode", ac.tax_category)
        _sub_rate(tc, _RAM, "RateApplicablePercent", ac.tax_category, ac.tax_rate)

    def _build_monetary_summary(self, parent: etree._Element, invoice: EN16931Invoice) -> None:
        s = _sub(parent, _RAM, "SpecifiedTradeSettlementHeaderMonetarySummation")
        for tag, val, rounding in [
            ("LineTotalAmount", invoice.sum_of_line_net_amounts, ROUND_HALF_UP),
            ("ChargeTotalAmount", invoice.charges_total, ROUND_HALF_UP),
            ("AllowanceTotalAmount", invoice.allowances_total, ROUND_HALF_UP),
            ("TaxBasisTotalAmount", invoice.tax_exclusive_amount, ROUND_HALF_UP),
            ("TaxTotalAmount", invoice.tax_total, ROUND_HALF_EVEN),
            ("RoundingAmount", invoice.rounding_amount, ROUND_HALF_UP),
            ("GrandTotalAmount", invoice.tax_inclusive_amount, ROUND_HALF_UP),
            ("TotalPrepaidAmount", invoice.prepaid_amount, ROUND_HALF_UP),
            ("DuePayableAmount", invoice.amount_due, ROUND_HALF_UP),
        ]:
            if tag == "RoundingAmount" and not val:
                continue
            el = _sub(s, _RAM, tag, format_amount(val, rounding_mode=rounding))
            # Per CII D16B, only the header TaxTotalAmount (BT-110) carries @currencyID,
            # in the invoice currency (BT-5). The other summation amounts must stay
            # attribute-free. EN16931 / Factur-X EXTENDED rules (BR-FXEXT-CO-15, BR-53)
            # require this attribute to be present and bound to InvoiceCurrencyCode.
            if tag == "TaxTotalAmount":
                el.set("currencyID", invoice.currency_code)
                if invoice.tax_total_in_accounting_currency is not None:
                    accounting = _sub(
                        s, _RAM, tag, _fmt_vat(invoice.tax_total_in_accounting_currency)
                    )
                    accounting.set("currencyID", invoice.vat_accounting_currency_code or "")

    def _build_line(self, parent: etree._Element, line: EN16931LineItem, currency: str) -> None:
        el = _sub(parent, _RAM, "IncludedSupplyChainTradeLineItem")
        doc = _sub(el, _RAM, "AssociatedDocumentLineDocument")
        _sub(doc, _RAM, "LineID", line.line_id)

        product = _sub(el, _RAM, "SpecifiedTradeProduct")
        if line.standard_article_id:
            gid = _sub(product, _RAM, "GlobalID", line.standard_article_id)
            if line.standard_article_id_scheme:
                gid.set("schemeID", line.standard_article_id_scheme)
        if line.seller_article_id:
            _sub(product, _RAM, "SellerAssignedID", line.seller_article_id)
        if line.buyer_article_id:
            _sub(product, _RAM, "BuyerAssignedID", line.buyer_article_id)
        _sub(product, _RAM, "Name", line.name)
        _sub_opt(product, _RAM, "Description", line.description)

        agreement = _sub(el, _RAM, "SpecifiedLineTradeAgreement")
        net_price = _sub(agreement, _RAM, "NetPriceProductTradePrice")
        _sub(net_price, _RAM, "ChargeAmount", self._format_unit_price(line.unit_price))
        if line.unit_price_base_quantity != Decimal("1"):
            bq = _sub(net_price, _RAM, "BasisQuantity", format(line.unit_price_base_quantity, "f"))
            bq.set("unitCode", line.unit_code)

        delivery = _sub(el, _RAM, "SpecifiedLineTradeDelivery")
        qty = _sub(delivery, _RAM, "BilledQuantity", format(line.quantity, "f"))
        qty.set("unitCode", line.unit_code)

        settlement = _sub(el, _RAM, "SpecifiedLineTradeSettlement")
        tax = _sub(settlement, _RAM, "ApplicableTradeTax")
        _sub(tax, _RAM, "TypeCode", "VAT")
        _sub(tax, _RAM, "CategoryCode", line.tax_category)
        _sub_rate(tax, _RAM, "RateApplicablePercent", line.tax_category, line.tax_rate)

        for ac in line.line_allowances:
            self._build_allowance_charge_cii(settlement, ac, currency)

        total = _sub(settlement, _RAM, "SpecifiedTradeSettlementLineMonetarySummation")
        _sub(total, _RAM, "LineTotalAmount", _fmt(line.line_net_amount))
        if line.buyer_accounting_reference:
            account = _sub(settlement, _RAM, "ReceivableSpecifiedTradeAccountingAccount")
            _sub(account, _RAM, "ID", line.buyer_accounting_reference)

    @staticmethod
    def _to_bytes(root: etree._Element, pretty_print: bool = True) -> bytes:
        return etree.tostring(
            root,
            xml_declaration=True,
            encoding="UTF-8",
            pretty_print=pretty_print,
        )


# ---------------------------------------------------------------------------
# CII Parser
# ---------------------------------------------------------------------------


class EN16931CIIParser:
    """Parse CII UN/CEFACT CrossIndustryInvoice XML into an :class:`EN16931Invoice`.

    Covers the EN 16931 core field set. ZUGFeRD / Factur-X national extensions
    are silently ignored; country parsers subclass and add extraction logic.

    Until 1.42.2, :class:`EN16931CIISerializer` wrote the preceding invoice, the
    billing period, the charge indicator and the line accounting reference in
    places the schema does not allow. Those places are still read, after the
    correct ones, so that documents already issued keep their values.
    """

    def parse(self, xml_bytes: bytes) -> EN16931Invoice:
        root = safe_fromstring(xml_bytes)
        return self._extract(root)

    def _extract(self, root: etree._Element) -> EN16931Invoice:
        ns = {"rsm": _RSM, "ram": _RAM, "udt": _UDT, "qdt": _QDT}

        def xpath_txt(path: str) -> str | None:
            results = root.xpath(path + "/text()", namespaces=ns)
            return str(results[0]).strip() if results else None

        def xpath_els(path: str) -> list[etree._Element]:
            return root.xpath(path, namespaces=ns)  # type: ignore[return-value]

        def xpath_el(path: str) -> etree._Element | None:
            r = xpath_els(path)
            return r[0] if r else None

        profile = (
            xpath_txt(
                "rsm:ExchangedDocumentContext/ram:GuidelineSpecifiedDocumentContextParameter/ram:ID"
            )
            or ""
        )
        business_process = xpath_txt(
            "rsm:ExchangedDocumentContext"
            "/ram:BusinessProcessSpecifiedDocumentContextParameter/ram:ID"
        )
        invoice_number = xpath_txt("rsm:ExchangedDocument/ram:ID") or ""
        type_code = xpath_txt("rsm:ExchangedDocument/ram:TypeCode") or "380"

        date_str = xpath_txt("rsm:ExchangedDocument/ram:IssueDateTime/udt:DateTimeString") or ""
        if len(date_str) != 8:
            raise ValueError("The document has no issue date (BT-2) in the form YYYYMMDD.")
        invoice_date = date.fromisoformat(f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}")

        note_el = xpath_el("rsm:ExchangedDocument/ram:IncludedNote/ram:Content")
        note = note_el.text.strip() if note_el is not None and note_el.text else None

        txn = "rsm:SupplyChainTradeTransaction"
        agreement = f"{txn}/ram:ApplicableHeaderTradeAgreement"
        delivery_path = f"{txn}/ram:ApplicableHeaderTradeDelivery"
        settlement = f"{txn}/ram:ApplicableHeaderTradeSettlement"

        currency = xpath_txt(f"{settlement}/ram:InvoiceCurrencyCode") or "EUR"
        accounting_currency = xpath_txt(f"{settlement}/ram:TaxCurrencyCode")
        buyer_reference = xpath_txt(f"{agreement}/ram:BuyerReference")

        seller_el = xpath_el(f"{agreement}/ram:SellerTradeParty")
        buyer_el = xpath_el(f"{agreement}/ram:BuyerTradeParty")
        seller = self._parse_party_cii(seller_el)
        buyer = self._parse_party_cii(buyer_el)

        purchase_order = xpath_txt(
            f"{agreement}/ram:BuyerOrderReferencedDocument/ram:IssuerAssignedID"
        )
        contract_ref = xpath_txt(f"{agreement}/ram:ContractReferencedDocument/ram:IssuerAssignedID")
        project_ref = xpath_txt(f"{agreement}/ram:SpecifiedProcuringProject/ram:ID")
        preceding = f"{settlement}/ram:InvoiceReferencedDocument[1]"
        if xpath_el(preceding) is None:
            preceding = f"{agreement}/ram:InvoiceReferencedDocument[1]"
        preceding_ref = xpath_txt(f"{preceding}/ram:IssuerAssignedID")
        preceding_date_str = xpath_txt(f"{preceding}/ram:FormattedIssueDateTime/qdt:DateTimeString")
        preceding_date: date | None = None
        if preceding_date_str and len(preceding_date_str) == 8:
            preceding_date = date.fromisoformat(
                f"{preceding_date_str[:4]}-{preceding_date_str[4:6]}-{preceding_date_str[6:]}"
            )

        delivery_date: date | None = None
        delivery_str = xpath_txt(
            f"{delivery_path}/ram:ActualDeliverySupplyChainEvent"
            "/ram:OccurrenceDateTime/udt:DateTimeString"
        )
        if delivery_str and len(delivery_str) == 8:
            delivery_date = date.fromisoformat(
                f"{delivery_str[:4]}-{delivery_str[4:6]}-{delivery_str[6:]}"
            )

        billing_start: date | None = None
        billing_end: date | None = None
        period = f"{settlement}/ram:BillingSpecifiedPeriod"
        if xpath_el(period) is None:
            period = f"{delivery_path}/ram:DeliverySpecifiedPeriod"
        period_start_str = xpath_txt(f"{period}/ram:StartDateTime/udt:DateTimeString")
        period_end_str = xpath_txt(f"{period}/ram:EndDateTime/udt:DateTimeString")
        if period_start_str and len(period_start_str) == 8:
            billing_start = date.fromisoformat(
                f"{period_start_str[:4]}-{period_start_str[4:6]}-{period_start_str[6:]}"
            )
        if period_end_str and len(period_end_str) == 8:
            billing_end = date.fromisoformat(
                f"{period_end_str[:4]}-{period_end_str[4:6]}-{period_end_str[6:]}"
            )

        payment_means = None
        pm_el = xpath_el(f"{settlement}/ram:SpecifiedTradeSettlementPaymentMeans")
        if pm_el is not None:
            payment_means = self._parse_payment_means_cii(pm_el)
            payment_means.creditor_id = xpath_txt(f"{settlement}/ram:CreditorReferenceID")
            payment_means.payment_id = xpath_txt(f"{settlement}/ram:PaymentReference")
            payment_means.mandate_reference = xpath_txt(
                f"{settlement}/ram:SpecifiedTradePaymentTerms/ram:DirectDebitMandateID"
            )

        payment_terms_txt = xpath_txt(
            f"{settlement}/ram:SpecifiedTradePaymentTerms/ram:Description"
        )
        due_str = xpath_txt(
            f"{settlement}/ram:SpecifiedTradePaymentTerms/ram:DueDateDateTime/udt:DateTimeString"
        )
        due_date: date | None = None
        if due_str and len(due_str) == 8:
            due_date = date.fromisoformat(f"{due_str[:4]}-{due_str[4:6]}-{due_str[6:]}")

        tax_lines = [
            self._parse_tax_cii(t) for t in xpath_els(f"{settlement}/ram:ApplicableTradeTax")
        ]

        allowances_charges = [
            self._parse_allowance_charge_cii(ac)
            for ac in xpath_els(f"{settlement}/ram:SpecifiedTradeAllowanceCharge")
        ]

        def dec(path: str, default: str = "0") -> Decimal:
            v = xpath_txt(path)
            return Decimal(v) if v else Decimal(default)

        summary = f"{settlement}/ram:SpecifiedTradeSettlementHeaderMonetarySummation"
        sum_lines = dec(f"{summary}/ram:LineTotalAmount")
        charges_total = dec(f"{summary}/ram:ChargeTotalAmount")
        allowances_total = dec(f"{summary}/ram:AllowanceTotalAmount")
        tax_excl = dec(f"{summary}/ram:TaxBasisTotalAmount")
        tax_total = Decimal("0")
        accounting_total: Decimal | None = None
        for el in reversed(xpath_els(f"{summary}/ram:TaxTotalAmount")):
            amount = Decimal((el.text or "").strip() or "0")
            if accounting_currency and el.get("currencyID") == accounting_currency != currency:
                accounting_total = amount
            else:
                tax_total = amount
        tax_incl = dec(f"{summary}/ram:GrandTotalAmount")
        rounding = dec(f"{summary}/ram:RoundingAmount")
        prepaid = dec(f"{summary}/ram:TotalPrepaidAmount")
        amount_due = dec(f"{summary}/ram:DuePayableAmount")

        line_items = [
            self._parse_line_cii(le)
            for le in xpath_els(f"{txn}/ram:IncludedSupplyChainTradeLineItem")
        ]

        return EN16931Invoice(
            profile=profile,
            business_process=business_process,
            invoice_number=invoice_number,
            invoice_date=invoice_date,
            invoice_type_code=type_code,
            currency_code=currency,
            vat_accounting_currency_code=accounting_currency,
            note=note,
            buyer_reference=buyer_reference,
            purchase_order_reference=purchase_order,
            contract_reference=contract_ref,
            project_reference=project_ref,
            billing_period_start=billing_start,
            billing_period_end=billing_end,
            delivery_date=delivery_date,
            seller=seller,
            buyer=buyer,
            sum_of_line_net_amounts=sum_lines,
            allowances_total=allowances_total,
            charges_total=charges_total,
            tax_exclusive_amount=tax_excl,
            tax_total=tax_total,
            tax_total_in_accounting_currency=accounting_total,
            tax_inclusive_amount=tax_incl,
            prepaid_amount=prepaid,
            rounding_amount=rounding,
            amount_due=amount_due,
            tax_lines=tax_lines,
            allowances_charges=allowances_charges,
            payment_means=payment_means,
            payment_terms=payment_terms_txt,
            due_date=due_date,
            line_items=line_items,
            preceding_invoice_reference=preceding_ref,
            preceding_invoice_date=preceding_date,
        )

    def _parse_party_cii(self, el: etree._Element | None) -> EN16931Party:
        if el is None:
            return EN16931Party(
                name="",
                address=EN16931Address(line_one="", city="", postcode="", country_code="XX"),
            )

        def txt(path: str) -> str | None:
            results = el.xpath(path + "/text()", namespaces={"ram": _RAM, "udt": _UDT})
            return str(results[0]).strip() if results else None

        name = txt("ram:Name")
        identifiers = [
            EN16931PartyIdentifier(
                id=value,
                scheme_id=element.get("schemeID"),
                scheme_name=element.get("schemeName"),
            )
            for local in ("ID", "GlobalID")
            for element in el.findall(_q(_RAM, local))
            if (value := (element.text or "").strip())
        ]
        vat_id = txt("ram:SpecifiedTaxRegistration/ram:ID[@schemeID='VA']")
        legal_els = el.xpath("ram:SpecifiedLegalOrganization/ram:ID", namespaces={"ram": _RAM})
        legal_el = legal_els[0] if legal_els else None
        legal_id = (legal_el.text or "").strip() if legal_el is not None else ""
        legal_scheme = legal_el.get("schemeID") if legal_el is not None and legal_id else None

        ep_el_list = el.xpath("ram:URIUniversalCommunication/ram:URIID", namespaces={"ram": _RAM})
        endpoint = None
        scheme = None
        if ep_el_list:
            ep_el = ep_el_list[0]
            endpoint = ep_el.text.strip() if ep_el.text else None
            scheme = ep_el.get("schemeID")

        addr_el_list = el.xpath("ram:PostalTradeAddress", namespaces={"ram": _RAM})
        addr_el = addr_el_list[0] if addr_el_list else None
        address = self._parse_address_cii(addr_el)

        contact_el_list = el.xpath("ram:DefinedTradeContact", namespaces={"ram": _RAM})
        contact_el = contact_el_list[0] if contact_el_list else None
        contact_name = contact_phone = contact_email = None
        if contact_el is not None:

            def ctxt(path: str) -> str | None:
                r = contact_el.xpath(path + "/text()", namespaces={"ram": _RAM})
                return str(r[0]).strip() if r else None

            contact_name = ctxt("ram:PersonName")
            contact_phone = ctxt("ram:TelephoneUniversalCommunication/ram:CompleteNumber")
            contact_email = ctxt("ram:EmailURIUniversalCommunication/ram:URIID")

        return EN16931Party(
            name=name or "",
            address=address,
            vat_id=vat_id,
            electronic_address=endpoint,
            electronic_address_scheme=scheme,
            contact_name=contact_name,
            contact_phone=contact_phone,
            contact_email=contact_email,
            legal_registration_id=legal_id or None,
            legal_registration_id_scheme=legal_scheme or None,
            identifiers=identifiers,
        )

    def _parse_address_cii(self, el: etree._Element | None) -> EN16931Address:
        if el is None:
            return EN16931Address(line_one="", city="", postcode="", country_code="XX")

        def txt(local: str) -> str | None:
            found = el.find(_q(_RAM, local))
            return found.text.strip() if found is not None and found.text else None

        return EN16931Address(
            line_one=txt("LineOne") or "",
            line_two=txt("LineTwo"),
            city=txt("CityName") or "",
            postcode=txt("PostcodeCode") or "",
            region=txt("CountrySubDivisionName"),
            country_code=txt("CountryID") or "XX",
        )

    def _parse_tax_cii(self, el: etree._Element) -> EN16931Tax:
        def txt(local: str) -> str | None:
            found = el.find(_q(_RAM, local))
            return found.text.strip() if found is not None and found.text else None

        return EN16931Tax(
            category=txt("CategoryCode") or "S",
            rate=Decimal(txt("RateApplicablePercent") or "0"),
            taxable_amount=Decimal(txt("BasisAmount") or "0"),
            tax_amount=Decimal(txt("CalculatedAmount") or "0"),
            exemption_reason=txt("ExemptionReason"),
            exemption_reason_code=txt("ExemptionReasonCode"),
        )

    def _parse_payment_means_cii(self, el: etree._Element) -> EN16931PaymentMeans:
        def txt(local: str) -> str | None:
            found = el.find(_q(_RAM, local))
            return found.text.strip() if found is not None and found.text else None

        type_code = txt("TypeCode") or "30"
        iban = bic = account_name = None
        acc_el = el.find(_q(_RAM, "PayeePartyCreditorFinancialAccount"))
        if acc_el is not None:
            iban_el = acc_el.find(_q(_RAM, "IBANID"))
            iban = iban_el.text.strip() if iban_el is not None and iban_el.text else None
            name_el = acc_el.find(_q(_RAM, "AccountName"))
            account_name = name_el.text.strip() if name_el is not None and name_el.text else None
        debited = el.find(f"{_q(_RAM, 'PayerPartyDebtorFinancialAccount')}/{_q(_RAM, 'IBANID')}")
        fi_el = el.find(_q(_RAM, "PayeeSpecifiedCreditorFinancialInstitution"))
        if fi_el is not None:
            bic_el = fi_el.find(_q(_RAM, "BICID"))
            bic = bic_el.text.strip() if bic_el is not None and bic_el.text else None

        return EN16931PaymentMeans(
            type_code=type_code,
            iban=iban,
            bic=bic,
            account_name=account_name,
            debited_account_id=debited.text.strip()
            if debited is not None and debited.text
            else None,
        )

    def _parse_allowance_charge_cii(self, el: etree._Element) -> EN16931AllowanceCharge:
        def txt(local: str) -> str | None:
            found = el.find(_q(_RAM, local))
            return found.text.strip() if found is not None and found.text else None

        indicator = txt(f"ChargeIndicator/{_q(_UDT, 'Indicator')}") or txt("ChargeIndicator") or ""
        is_charge = indicator.lower() in ("true", "1")
        amount = Decimal(txt("ActualAmount") or "0")
        base_el = el.find(_q(_RAM, "BasisAmount"))
        base_amount = Decimal(base_el.text or "0") if base_el is not None else None
        pct_el = el.find(_q(_RAM, "CalculationPercent"))
        percentage = Decimal(pct_el.text or "0") if pct_el is not None else None

        tc = el.find(_q(_RAM, "CategoryTradeTax"))
        tax_category = "S"
        tax_rate = Decimal("0")
        if tc is not None:
            cat = tc.find(_q(_RAM, "CategoryCode"))
            tax_category = cat.text.strip() if cat is not None and cat.text else "S"
            rate = tc.find(_q(_RAM, "RateApplicablePercent"))
            tax_rate = Decimal(rate.text or "0") if rate is not None else Decimal("0")

        return EN16931AllowanceCharge(
            is_charge=is_charge,
            amount=amount,
            base_amount=base_amount,
            percentage=percentage,
            reason=txt("Reason"),
            reason_code=txt("ReasonCode"),
            tax_category=tax_category,
            tax_rate=tax_rate,
        )

    def _parse_line_cii(self, el: etree._Element) -> EN16931LineItem:
        ns = {"ram": _RAM, "udt": _UDT}

        def txt(path: str) -> str | None:
            r = el.xpath(path + "/text()", namespaces=ns)
            return str(r[0]).strip() if r else None

        line_id = txt("ram:AssociatedDocumentLineDocument/ram:LineID") or "1"
        name = txt("ram:SpecifiedTradeProduct/ram:Name") or ""
        description = txt("ram:SpecifiedTradeProduct/ram:Description")
        seller_id = txt("ram:SpecifiedTradeProduct/ram:SellerAssignedID")
        buyer_id = txt("ram:SpecifiedTradeProduct/ram:BuyerAssignedID")
        std_id = txt("ram:SpecifiedTradeProduct/ram:GlobalID")

        global_els = el.xpath("ram:SpecifiedTradeProduct/ram:GlobalID", namespaces=ns)
        std_scheme = global_els[0].get("schemeID") if global_els else None

        qty_els = el.xpath("ram:SpecifiedLineTradeDelivery/ram:BilledQuantity", namespaces=ns)
        quantity = Decimal("1")
        unit_code = "C62"
        if qty_els:
            quantity = Decimal(qty_els[0].text or "1")
            unit_code = qty_els[0].get("unitCode", "C62")

        # Factur-X EXTENDED allows up to three net prices: old (TypeCode AAL), new
        # (AAK) and the applicable one without TypeCode, which is BT-146.
        net_price = "ram:SpecifiedLineTradeAgreement/ram:NetPriceProductTradePrice"
        if el.xpath(f"{net_price}[not(ram:TypeCode)]", namespaces=ns):
            net_price += "[not(ram:TypeCode)]"
        price_els = el.xpath(f"{net_price}/ram:ChargeAmount", namespaces=ns)
        unit_price = Decimal(price_els[0].text or "0") if price_els else Decimal("0")

        bq_els = el.xpath(f"{net_price}/ram:BasisQuantity", namespaces=ns)
        unit_price_base = Decimal(bq_els[0].text or "1") if bq_els else Decimal("1")

        total_els = el.xpath(
            "ram:SpecifiedLineTradeSettlement"
            "/ram:SpecifiedTradeSettlementLineMonetarySummation/ram:LineTotalAmount",
            namespaces=ns,
        )
        line_net = Decimal(total_els[0].text or "0") if total_els else Decimal("0")

        account = "ram:SpecifiedLineTradeSettlement/ram:ReceivableSpecifiedTradeAccountingAccount"
        acc_ref = txt(f"{account}/ram:ID") or txt(account)

        tax_cat_els = el.xpath(
            "ram:SpecifiedLineTradeSettlement/ram:ApplicableTradeTax/ram:CategoryCode",
            namespaces=ns,
        )
        tax_category = tax_cat_els[0].text.strip() if tax_cat_els and tax_cat_els[0].text else "S"

        tax_rate_els = el.xpath(
            "ram:SpecifiedLineTradeSettlement/ram:ApplicableTradeTax/ram:RateApplicablePercent",
            namespaces=ns,
        )
        tax_rate = Decimal(tax_rate_els[0].text or "0") if tax_rate_els else Decimal("0")

        line_ac_els = el.xpath(
            "ram:SpecifiedLineTradeSettlement/ram:SpecifiedTradeAllowanceCharge",
            namespaces=ns,
        )
        line_allowances = [self._parse_allowance_charge_cii(ac) for ac in line_ac_els]

        return EN16931LineItem(
            line_id=line_id,
            name=name,
            description=description,
            quantity=quantity,
            unit_code=unit_code,
            unit_price=unit_price,
            unit_price_base_quantity=unit_price_base,
            line_net_amount=line_net,
            tax_category=tax_category,
            tax_rate=tax_rate,
            buyer_accounting_reference=acc_ref,
            seller_article_id=seller_id,
            buyer_article_id=buyer_id,
            standard_article_id=std_id,
            standard_article_id_scheme=std_scheme,
            line_allowances=line_allowances,
        )


# ---------------------------------------------------------------------------
# UBL 2.1 with the optional fields of EN16931ExtendedInvoice
# ---------------------------------------------------------------------------

_EXT = "urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2"

# Element order of the UBL 2.1 schemas, limited to what these classes and
# their base classes write. An element is inserted before the first one that
# must follow it.
_ROOT_ORDER = (
    "UBLExtensions", "CustomizationID", "ProfileID", "ID", "CopyIndicator", "UUID",
    "IssueDate", "IssueTime", "DueDate", "TaxPointDate", "InvoiceTypeCode",
    "CreditNoteTypeCode", "Note", "DocumentCurrencyCode", "TaxCurrencyCode",
    "BuyerReference", "InvoicePeriod", "OrderReference", "BillingReference",
    "ContractDocumentReference", "AdditionalDocumentReference", "ProjectReference",
    "AccountingSupplierParty", "AccountingCustomerParty", "TaxRepresentativeParty",
    "Delivery", "PaymentMeans", "PaymentTerms", "AllowanceCharge", "TaxExchangeRate",
    "TaxTotal", "LegalMonetaryTotal", "InvoiceLine", "CreditNoteLine",
)  # fmt: skip
# The CreditNote schema has the exchange rate before the allowances and charges.
_CREDIT_NOTE_ROOT_ORDER = tuple(
    name
    for entry in _ROOT_ORDER
    if entry != "TaxExchangeRate"
    for name in (("TaxExchangeRate", entry) if entry == "AllowanceCharge" else (entry,))
)
_ADDRESS_ORDER = (
    "StreetName", "AdditionalStreetName", "CityName", "PostalZone", "CountrySubentity",
    "CountrySubentityCode", "AddressLine", "Country",
)  # fmt: skip
_ITEM_ORDER = (
    "Description", "Name", "BuyersItemIdentification", "SellersItemIdentification",
    "StandardItemIdentification", "AdditionalItemIdentification",
    "ItemSpecificationDocumentReference", "OriginCountry", "CommodityClassification",
    "ClassifiedTaxCategory",
)  # fmt: skip
_LINE_ORDER = (
    "ID", "InvoicedQuantity", "CreditedQuantity", "LineExtensionAmount", "AccountingCost",
    "InvoicePeriod", "OrderLineReference", "DocumentReference", "AllowanceCharge", "Item",
    "Price", "ItemPriceExtension",
)  # fmt: skip


def _insert_in_order(
    parent: etree._Element, element: etree._Element, order: tuple[str, ...]
) -> None:
    """Place *element* under *parent*, keeping the schema sequence *order*."""
    rank = order.index(etree.QName(element).localname)
    for position, child in enumerate(parent):
        name = etree.QName(child).localname
        if name in order and order.index(name) > rank:
            parent.insert(position, element)
            return
    parent.append(element)


def _new(ns: str, local: str, text: str | None = None) -> etree._Element:
    el = etree.Element(_q(ns, local))
    if text is not None:
        el.text = text
    return el


class EN16931ExtendedUBLSerializer(EN16931UBLSerializer):
    """UBL 2.1 serialiser for :class:`EN16931ExtendedInvoice`.

    A field that is not set adds nothing, so an invoice without any of them is
    written as :class:`EN16931UBLSerializer` writes it, except that
    ``BuyersItemIdentification`` comes before ``SellersItemIdentification``
    as the UBL schema requires.

    Country subclasses override ``_get_ubl_extensions`` to build their own
    extension elements, ``_complete_line`` to add line elements (with
    ``_add_to_item`` for those inside ``cac:Item``) and ``_build_party`` to add
    party elements.
    """

    def _get_ubl_extensions(self, invoice: EN16931ExtendedInvoice) -> list[etree._Element]:
        """Return the elements to place in ``ext:UBLExtensions``, one per extension."""
        elements = []
        for xml in invoice.ubl_extensions:
            try:
                elements.append(safe_fromstring(xml.encode("utf-8")))
            except (etree.XMLSyntaxError, ValueError) as exc:
                raise DocumentGenerationError(f"ubl_extensions is not valid XML: {exc}") from exc
        return elements

    def _build_root(self, invoice: EN16931Invoice) -> etree._Element:
        if not isinstance(invoice, EN16931ExtendedInvoice):
            raise DocumentGenerationError(f"{type(self).__name__} needs an EN16931ExtendedInvoice.")
        root = super()._build_root(invoice)
        is_credit_note = etree.QName(root.tag).localname == "CreditNote"

        def add(element: etree._Element) -> None:
            order = _CREDIT_NOTE_ROOT_ORDER if is_credit_note else _ROOT_ORDER
            _insert_in_order(root, element, order)

        if isinstance(invoice, EN16931PintInvoice):
            if invoice.invoice_type_code_name:
                tag = "CreditNoteTypeCode" if is_credit_note else "InvoiceTypeCode"
                type_code = root.find(_q(_CBC, tag))
                if type_code is not None:
                    type_code.set("name", invoice.invoice_type_code_name)
            if invoice.exchange_rate is not None:
                add(self._build_exchange_rate(invoice, invoice.exchange_rate))

        extensions = self._get_ubl_extensions(invoice)
        if extensions:
            wrapper = etree.Element(_q(_EXT, "UBLExtensions"), nsmap={"ext": _EXT})
            for element in extensions:
                extension = _sub(wrapper, _EXT, "UBLExtension")
                _sub(extension, _EXT, "ExtensionContent").append(element)
            add(wrapper)
        if invoice.copy_indicator is not None:
            add(_new(_CBC, "CopyIndicator", "true" if invoice.copy_indicator else "false"))
        if invoice.issue_time is not None:
            add(_new(_CBC, "IssueTime", invoice.issue_time.replace(microsecond=0).isoformat()))
        for note in invoice.additional_notes:
            if note:
                add(_new(_CBC, "Note", note))
        if invoice.tax_point_date_code:
            period = root.find(_q(_CAC, "InvoicePeriod"))
            if period is None:
                period = _new(_CAC, "InvoicePeriod")
                add(period)
            _sub(period, _CBC, "DescriptionCode", invoice.tax_point_date_code)
        for attachment in invoice.attachments:
            add(self._build_attachment(attachment))

        supplier = root.find(_q(_CAC, "AccountingSupplierParty"))
        if supplier is not None:
            if invoice.seller_additional_legal_info:
                legal = supplier.find(f"{_q(_CAC, 'Party')}/{_q(_CAC, 'PartyLegalEntity')}")
                if legal is not None:
                    _sub(legal, _CBC, "CompanyLegalForm", invoice.seller_additional_legal_info)
            contact = invoice.seller_contact
            if contact and (contact.id or contact.name):
                el = _sub(supplier, _CAC, "SellerContact")
                _sub_opt(el, _CBC, "ID", contact.id)
                _sub_opt(el, _CBC, "Name", contact.name)

        if invoice.tax_representative:
            add(self._build_tax_representative(invoice.tax_representative))

        self._complete_lines(root, invoice)
        lines = root.findall(_q(_CAC, "InvoiceLine")) or root.findall(_q(_CAC, "CreditNoteLine"))
        for element, line in zip(lines, invoice.line_items, strict=True):
            self._complete_line(element, line, invoice)
        if isinstance(invoice, EN16931PintInvoice):
            self._complete_preceding_reference(root, invoice)
            if invoice.delivery is not None:
                delivery = root.find(_q(_CAC, "Delivery"))
                if delivery is None:
                    delivery = _new(_CAC, "Delivery")
                    add(delivery)
                self._complete_delivery(delivery, invoice.delivery)
                if len(delivery) == 0:
                    root.remove(delivery)
        return root

    def _complete_line(
        self, element: etree._Element, line: EN16931LineItem, invoice: EN16931ExtendedInvoice
    ) -> None:
        """Add to a written line the elements of ``EN16931PintLineItem``."""
        if not isinstance(line, EN16931PintLineItem):
            return
        if line.period_start or line.period_end:
            period = _new(_CAC, "InvoicePeriod")
            if line.period_start:
                _sub(period, _CBC, "StartDate", _date_ubl(line.period_start))
            if line.period_end:
                _sub(period, _CBC, "EndDate", _date_ubl(line.period_end))
            _insert_in_order(element, period, _LINE_ORDER)
        if line.origin_country_code:
            country = _new(_CAC, "OriginCountry")
            _sub(country, _CBC, "IdentificationCode", line.origin_country_code.upper())
            self._add_to_item(element, country)

    @staticmethod
    def _add_to_item(line_element: etree._Element, element: etree._Element) -> None:
        """Place *element* in the ``cac:Item`` of a line, in schema order."""
        item = line_element.find(_q(_CAC, "Item"))
        if item is None:
            raise DocumentGenerationError("The line has no cac:Item.")
        _insert_in_order(item, element, _ITEM_ORDER)

    @staticmethod
    def _complete_preceding_reference(root: etree._Element, invoice: EN16931PintInvoice) -> None:
        reference = root.find(
            f"{_q(_CAC, 'BillingReference')}/{_q(_CAC, 'InvoiceDocumentReference')}"
        )
        if reference is None:
            return
        if invoice.preceding_invoice_uuid:
            uuid = _new(_CBC, "UUID", invoice.preceding_invoice_uuid)
            reference.insert(1, uuid)  # after cbc:ID
        _sub_opt(reference, _CBC, "DocumentStatusCode", invoice.preceding_invoice_status_code)

    def _complete_delivery(self, element: etree._Element, delivery: EN16931Delivery) -> None:
        """Add the location, party, terms and shipment after the delivery date."""
        address = delivery.address
        if delivery.location_id or address is not None:
            location = _sub(element, _CAC, "DeliveryLocation")
            if delivery.location_id:
                identifier = _sub(location, _CBC, "ID", delivery.location_id)
                if delivery.location_scheme_id:
                    identifier.set("schemeID", delivery.location_scheme_id)
            if address is not None:
                el = _sub(location, _CAC, "Address")
                _sub_opt(el, _CBC, "StreetName", address.line_one)
                _sub_opt(el, _CBC, "AdditionalStreetName", address.line_two)
                _sub_opt(el, _CBC, "CityName", address.city)
                _sub_opt(el, _CBC, "PostalZone", address.postcode)
                _sub_opt(el, _CBC, "CountrySubentity", address.region)
                _sub_opt(el, _CBC, "CountrySubentityCode", address.country_subentity_code)
                if address.line_three:
                    _sub(_sub(el, _CAC, "AddressLine"), _CBC, "Line", address.line_three)
                country = _sub(el, _CAC, "Country")
                _sub(country, _CBC, "IdentificationCode", address.country_code.upper())
        if delivery.party_name:
            party = _sub(element, _CAC, "DeliveryParty")
            _sub(_sub(party, _CAC, "PartyName"), _CBC, "Name", delivery.party_name)
        if delivery.terms_id:
            terms = _sub(_sub(element, _CAC, "DeliveryTerms"), _CBC, "ID", delivery.terms_id)
            if delivery.terms_scheme_id:
                terms.set("schemeID", delivery.terms_scheme_id)
        if delivery.shipment_id:
            shipment = _sub(element, _CAC, "Shipment")
            _sub(shipment, _CBC, "ID", delivery.shipment_id)
            if delivery.shipment_delivery_date:
                arrival = _sub(shipment, _CAC, "Delivery")
                date_text = _date_ubl(delivery.shipment_delivery_date)
                _sub(arrival, _CBC, "ActualDeliveryDate", date_text)

    def _build_allowance_charge(
        self, parent: etree._Element, ac: EN16931AllowanceCharge, currency: str
    ) -> None:
        super()._build_allowance_charge(parent, ac, currency)
        if not isinstance(ac, EN16931PintAllowanceCharge):
            return
        category = parent[-1].find(_q(_CAC, "TaxCategory"))
        assert category is not None
        scheme = category[-1]
        for tag, value in (
            ("TaxExemptionReasonCode", ac.exemption_reason_code),
            ("TaxExemptionReason", ac.exemption_reason),
        ):
            if value:
                scheme.addprevious(_new(_CBC, tag, value))

    @staticmethod
    def _build_exchange_rate(invoice: EN16931Invoice, rate: Decimal) -> etree._Element:
        if not invoice.vat_accounting_currency_code:
            raise DocumentGenerationError(
                "exchange_rate needs vat_accounting_currency_code (BT-6), its target currency."
            )
        element = _new(_CAC, "TaxExchangeRate")
        _sub(element, _CBC, "SourceCurrencyCode", invoice.currency_code)
        _sub(element, _CBC, "TargetCurrencyCode", invoice.vat_accounting_currency_code)
        _sub(element, _CBC, "CalculationRate", _fmt_exact(rate))
        return element

    def _build_address(self, parent: etree._Element, addr: EN16931Address) -> None:
        super()._build_address(parent, addr)
        if not isinstance(addr, EN16931ExtendedAddress):
            return
        element = parent[-1]
        if addr.country_subentity_code:
            code = _new(_CBC, "CountrySubentityCode", addr.country_subentity_code)
            _insert_in_order(element, code, _ADDRESS_ORDER)
        if addr.line_three:
            line = _new(_CAC, "AddressLine")
            _sub(line, _CBC, "Line", addr.line_three)
            _insert_in_order(element, line, _ADDRESS_ORDER)

    @staticmethod
    def _build_attachment(attachment: EN16931Attachment) -> etree._Element:
        reference = _new(_CAC, "AdditionalDocumentReference")
        _sub(reference, _CBC, "ID", attachment.id)
        if isinstance(attachment, EN16931PintAttachment):
            _sub_opt(reference, _CBC, "UUID", attachment.uuid)
        _sub_opt(reference, _CBC, "DocumentTypeCode", attachment.document_type_code)
        _sub_opt(reference, _CBC, "DocumentDescription", attachment.description)
        if attachment.content_base64 is not None or attachment.external_uri:
            body = _sub(reference, _CAC, "Attachment")
            if attachment.content_base64 is not None:
                binary = _sub(
                    body,
                    _CBC,
                    "EmbeddedDocumentBinaryObject",
                    "".join(attachment.content_base64.split()),
                )
                binary.set("mimeCode", attachment.mime_code or "")
                binary.set("filename", attachment.filename or "")
            if attachment.external_uri:
                external = _sub(body, _CAC, "ExternalReference")
                _sub(external, _CBC, "URI", attachment.external_uri)
        return reference

    def _build_tax_representative(self, party: EN16931Party) -> etree._Element:
        element = _new(_CAC, "TaxRepresentativeParty")
        _sub(_sub(element, _CAC, "PartyName"), _CBC, "Name", party.name)
        self._build_address(element, party.address)
        for company_id, scheme_code in self._get_party_tax_schemes(party):
            registration = _sub(element, _CAC, "PartyTaxScheme")
            _sub(registration, _CBC, "CompanyID", company_id)
            _sub(_sub(registration, _CAC, "TaxScheme"), _CBC, "ID", scheme_code)
        return element

    @staticmethod
    def _complete_lines(root: etree._Element, invoice: EN16931ExtendedInvoice) -> None:
        lines = root.findall(_q(_CAC, "InvoiceLine")) or root.findall(_q(_CAC, "CreditNoteLine"))
        for element, line in zip(lines, invoice.line_items, strict=True):
            item = element.find(_q(_CAC, "Item"))
            if item is None:
                continue
            buyers = item.find(_q(_CAC, "BuyersItemIdentification"))
            if buyers is not None:
                item.remove(buyers)
                _insert_in_order(item, buyers, _ITEM_ORDER)
            for classification in line.classifications:
                wrapper = _new(_CAC, "CommodityClassification")
                code = _sub(wrapper, _CBC, "ItemClassificationCode", classification.code)
                code.set("listID", classification.list_id)
                if classification.list_version_id:
                    code.set("listVersionID", classification.list_version_id)
                _insert_in_order(item, wrapper, _ITEM_ORDER)


class EN16931ExtendedUBLParser(EN16931UBLParser):
    """UBL 2.1 parser that returns an :class:`EN16931ExtendedInvoice`.

    A country parser sets ``_invoice_model`` to its own subclass. With
    ``_read_pint_details`` as well, and a model that extends
    ``EN16931PintInvoice``, it reads the delivery, line period, origin country,
    preceding invoice UUID and status, document UUID and allowance exemption
    reason fields. It is off by default because a subclass may already read some
    of these elements into fields of its own. Override ``_read_pint_line`` or
    ``_read_pint_invoice`` to fill further fields.
    """

    _invoice_model: type[EN16931ExtendedInvoice] = EN16931ExtendedInvoice
    _read_pint_details: bool = False

    def _reads_pint_details(self) -> bool:
        return self._read_pint_details and issubclass(self._invoice_model, EN16931PintInvoice)

    def parse(self, xml_bytes: bytes) -> EN16931ExtendedInvoice:
        return self._extract(safe_fromstring(xml_bytes))

    @staticmethod
    def _add_party_fields(data: dict[str, Any], party: etree._Element) -> None:
        """Add to *data* the address fields of ``EN16931ExtendedAddress`` that the XML holds."""
        ns = {"cbc": _CBC, "cac": _CAC}
        address = party.find("cac:PostalAddress", ns)
        if address is None:
            return
        for field, path in (
            ("line_three", "cac:AddressLine/cbc:Line"),
            ("country_subentity_code", "cbc:CountrySubentityCode"),
        ):
            value = (address.findtext(path, namespaces=ns) or "").strip()
            if value:
                data["address"][field] = value

    def _read_pint_line(self, data: dict[str, Any], line: etree._Element) -> None:
        """Add to *data* the fields of ``EN16931PintLineItem`` that the XML holds."""
        if not self._reads_pint_details():
            return
        ns = {"cbc": _CBC, "cac": _CAC}
        for field, path in (
            ("period_start", "cac:InvoicePeriod/cbc:StartDate"),
            ("period_end", "cac:InvoicePeriod/cbc:EndDate"),
            ("origin_country_code", "cac:Item/cac:OriginCountry/cbc:IdentificationCode"),
        ):
            value = (line.findtext(path, namespaces=ns) or "").strip()
            if value:
                data[field] = value

    def _read_pint_invoice(self, data: dict[str, Any], root: etree._Element) -> None:
        """Add to *data* the document level fields of ``EN16931PintInvoice``."""
        if not self._reads_pint_details():
            return
        ns = {"cbc": _CBC, "cac": _CAC}

        def text(element: etree._Element, path: str) -> str | None:
            return (element.findtext(path, namespaces=ns) or "").strip() or None

        def scheme(path: str) -> str | None:
            found = root.find(path, ns)
            return found.get("schemeID") if found is not None else None

        reference = "cac:BillingReference/cac:InvoiceDocumentReference"
        data["preceding_invoice_uuid"] = text(root, f"{reference}/cbc:UUID")
        data["preceding_invoice_status_code"] = text(root, f"{reference}/cbc:DocumentStatusCode")

        element = root.find("cac:Delivery", ns)
        if element is not None:
            address = None
            found = element.find("cac:DeliveryLocation/cac:Address", ns)
            if found is not None:
                address = {
                    field: text(found, path)
                    for field, path in (
                        ("line_one", "cbc:StreetName"),
                        ("line_two", "cbc:AdditionalStreetName"),
                        ("line_three", "cac:AddressLine/cbc:Line"),
                        ("city", "cbc:CityName"),
                        ("postcode", "cbc:PostalZone"),
                        ("region", "cbc:CountrySubentity"),
                        ("country_subentity_code", "cbc:CountrySubentityCode"),
                        ("country_code", "cac:Country/cbc:IdentificationCode"),
                    )
                }
            delivery = {
                "party_name": text(element, "cac:DeliveryParty/cac:PartyName/cbc:Name"),
                "location_id": text(element, "cac:DeliveryLocation/cbc:ID"),
                "location_scheme_id": scheme("cac:Delivery/cac:DeliveryLocation/cbc:ID"),
                "address": address,
                "terms_id": text(element, "cac:DeliveryTerms/cbc:ID"),
                "terms_scheme_id": scheme("cac:Delivery/cac:DeliveryTerms/cbc:ID"),
                "shipment_id": text(element, "cac:Shipment/cbc:ID"),
                "shipment_delivery_date": text(
                    element, "cac:Shipment/cac:Delivery/cbc:ActualDeliveryDate"
                ),
            }
            if any(delivery.values()):
                data["delivery"] = delivery

        for charge, found in zip(
            data["allowances_charges"], root.findall("cac:AllowanceCharge", ns), strict=True
        ):
            charge["exemption_reason_code"] = text(
                found, "cac:TaxCategory/cbc:TaxExemptionReasonCode"
            )
            charge["exemption_reason"] = text(found, "cac:TaxCategory/cbc:TaxExemptionReason")

    def _extract(self, root: etree._Element) -> EN16931ExtendedInvoice:
        base = super()._extract(root)
        is_credit_note = etree.QName(root.tag).localname == "CreditNote"
        ns = {"cbc": _CBC, "cac": _CAC, "ext": _EXT}

        def text(element: etree._Element, path: str) -> str | None:
            found = element.find(path, ns)
            value = found.text.strip() if found is not None and found.text else ""
            return value or None

        notes = [n.text.strip() for n in root.findall("cbc:Note", ns) if n.text and n.text.strip()]
        issue_time = text(root, "cbc:IssueTime")
        copy = text(root, "cbc:CopyIndicator")

        contact_el = root.find("cac:AccountingSupplierParty/cac:SellerContact", ns)
        contact = (
            EN16931SellerContact(id=text(contact_el, "cbc:ID"), name=text(contact_el, "cbc:Name"))
            if contact_el is not None
            else None
        )

        representative = None
        rep_el = root.find("cac:TaxRepresentativeParty", ns)
        if rep_el is not None:
            vat_id = next(
                (
                    text(r, "cbc:CompanyID")
                    for r in rep_el.findall("cac:PartyTaxScheme", ns)
                    if (text(r, "cac:TaxScheme/cbc:ID") or "").upper() == "VAT"
                ),
                None,
            )
            representative = EN16931Party.model_validate(
                {
                    "name": text(rep_el, "cac:PartyName/cbc:Name") or "",
                    "address": self._parse_address(rep_el.find("cac:PostalAddress", ns)),
                    "vat_id": vat_id,
                }
            )

        pint = self._reads_pint_details()
        attachment_model = EN16931PintAttachment if pint else EN16931Attachment
        attachments = []
        for reference in root.findall("cac:AdditionalDocumentReference", ns):
            # In a credit note, type 50 without a file is the project reference (BT-11).
            if (
                is_credit_note
                and text(reference, "cbc:DocumentTypeCode") == "50"
                and reference.find("cac:Attachment", ns) is None
            ):
                continue
            binary = reference.find("cac:Attachment/cbc:EmbeddedDocumentBinaryObject", ns)
            attachments.append(
                attachment_model(
                    **({"uuid": text(reference, "cbc:UUID")} if pint else {}),
                    id=text(reference, "cbc:ID") or "",
                    description=text(reference, "cbc:DocumentDescription"),
                    document_type_code=text(reference, "cbc:DocumentTypeCode"),
                    external_uri=text(reference, "cac:Attachment/cac:ExternalReference/cbc:URI"),
                    content_base64=(binary.text or "").strip() if binary is not None else None,
                    mime_code=binary.get("mimeCode") if binary is not None else None,
                    filename=binary.get("filename") if binary is not None else None,
                )
            )

        extensions = [
            etree.tostring(child, encoding="unicode", with_tail=False)
            for content in root.findall(
                "ext:UBLExtensions/ext:UBLExtension/ext:ExtensionContent", ns
            )
            for child in content.iterchildren(tag=etree.Element)
        ]

        line_tag = "cac:CreditNoteLine" if is_credit_note else "cac:InvoiceLine"
        lines = []
        for element, line in zip(root.findall(line_tag, ns), base.line_items, strict=True):
            classifications = [
                EN16931ItemClassification(
                    code=(code.text or "").strip(),
                    list_id=code.get("listID", ""),
                    list_version_id=code.get("listVersionID"),
                )
                for code in element.findall(
                    "cac:Item/cac:CommodityClassification/cbc:ItemClassificationCode", ns
                )
            ]
            lines.append(
                EN16931ExtendedLineItem(**line.model_dump(), classifications=classifications)
            )

        parties = {}
        for field, wrapper_name in (
            ("seller", "AccountingSupplierParty"),
            ("buyer", "AccountingCustomerParty"),
        ):
            data = getattr(base, field).model_dump()
            party_el = root.find(f"cac:{wrapper_name}/cac:Party", ns)
            if party_el is not None:
                self._add_party_fields(data, party_el)
            parties[field] = data

        type_code = root.find("cbc:InvoiceTypeCode", ns)
        if type_code is None:
            type_code = root.find("cbc:CreditNoteTypeCode", ns)
        rate = text(root, "cac:TaxExchangeRate/cbc:CalculationRate")

        line_data = [line.model_dump() for line in lines]
        for data_line, element in zip(line_data, root.findall(line_tag, ns), strict=True):
            self._read_pint_line(data_line, element)

        fields: dict[str, Any] = {
            **base.model_dump(exclude={"line_items", "seller", "buyer"}),
            **parties,
            "document_uuid": text(root, "cbc:UUID"),
            "invoice_type_code_name": (type_code.get("name") if type_code is not None else None),
            "exchange_rate": Decimal(rate) if rate else None,
            "line_items": line_data,
            "issue_time": time.fromisoformat(issue_time) if issue_time else None,
            "copy_indicator": copy in ("true", "1") if copy else None,
            "note": notes[0] if notes else None,
            "additional_notes": notes[1:],
            "tax_point_date_code": text(root, "cac:InvoicePeriod/cbc:DescriptionCode"),
            "seller_additional_legal_info": text(
                root,
                "cac:AccountingSupplierParty/cac:Party/cac:PartyLegalEntity/cbc:CompanyLegalForm",
            ),
            "seller_contact": contact,
            "tax_representative": representative,
            "attachments": attachments,
            "ubl_extensions": extensions,
        }
        self._read_pint_invoice(fields, root)
        return self._invoice_model.model_validate(fields)
