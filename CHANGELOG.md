# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.46.2] - 2027-01-02

Upgrade is recommended for every installation that reads XML received from others.

### Security
- A comment or processing instruction inside a value no longer shortens it. `182<!-- c -->.50` was read as `182`, and an IBAN as its first characters, while validation saw the full value. `safe_fromstring`, and with it the UBL and CII parsers, now returns the whole value.

### Changed
- `safe_fromstring` drops comments, and processing instructions in an element without child elements. Code that used its result to rewrite a document no longer keeps them. Signing, signature verification and `AS4InboundMessage.business_document_xml` still work on the document as received.

### Fixed
- `BaseEInvoicingClient`: a 401 on a static bearer token is raised with the server's status and body, with no second attempt. It was reported as `static_bearer_token is not set`.
- `invalidate_token()` no longer deletes the static bearer token.

## [1.46.1] - 2027-01-02

Signature fixes. **Signatures made by `XAdESEPESSigner` and `XMLDSigSigner` up to 1.46.0 do not verify.** Sign those documents again. Upgrade is recommended for every installation that signs.

### Fixed
- `XAdESEPESSigner` and `XMLDSigSigner` canonicalise each signed part in its place in the document, so digests and `SignatureValue` now verify. Two faults: `ds:SignedInfo` and `xades:SignedProperties` were canonicalised before they had the namespaces of the document, and a canonicalised sub-element gained `xmlns=""` on deeper elements.
- `canonicalize_c14n11` and the SMP signature check no longer add `xmlns=""` to deeper elements.
- The signer service and `SignerClient` handle documents above 64 KiB. A request above the 64 MB limit is answered with `request too large`, and `SignerClient` raises `SignerError` on a broken connection or an oversized response.

### Added
- `verify()` on `XAdESEPESSigner` and `XMLDSigSigner` checks digests, signature value and what the signature covers. It does not check trust in the certificate. It replaces the `NotImplementedError`.

### Changed
- `XMLDSigSigner` writes `<Signature xmlns="http://www.w3.org/2000/09/xmldsig#">` without the `ds:` prefix, as the NF-e and CT-e manuals require. Code that searches the text for `ds:Signature` must search by namespace.
- `CAdESSigner` adds the `signing-certificate-v2` signed attribute (ESS certificate identifier, SHA-256).

## [1.46.0] - 2027-01-01

Stricter input handling in the validators. No change to generated XML. Documents that were reported valid can now be refused.

### Security
- Validators and `safe_fromstring` no longer accept a document with a document type declaration (DOCTYPE). All validators read input through the same parse step. Upgrade is recommended for every installation that validates documents received from others.

### Added
- `expected_roots` on `SchematronValidator`, `SaxonSchematronValidator` and `load_schematron_validator`, to name the root elements a rule set is written for.

### Changed
- A Schematron report with no fired rule and no error is invalid (`NO-RULE-FIRED`). A hand-written stylesheet must emit `svrl:fired-rule`, as compiled Schematron does.
- A document whose root the stylesheet never mentions (by namespace, or by name without one) is refused (`UNEXPECTED-ROOT`). This does not apply when `expected_roots` is given, or to a stylesheet that imports or includes other files or declares no document namespace.
- `en16931_base_schematron_validator` accepts only a UBL `Invoice` or `CreditNote`.
- The Saxon validator refuses a document above 50 MB, the limit the other validators already had.
- `safe_fromstring` raises `etree.XMLSyntaxError` for a document with a DOCTYPE.

### Fixed
- The Saxon validator reads documents in ISO-8859-1 and UTF-16.
- `validate()` returns a finding instead of raising on an oversized document or a failed transform.
- The lxml and XSD validators read text nodes above 10 MB, such as embedded attachments.

## [1.45.0] - 2027-01-01

Changes for Factur-X 1.10 / ZUGFeRD 2.6. No change to the XML written by the serializers, and no change to existing signatures.

### Added
- `PDFEmbedder.embed(..., xmp_version=...)` sets `fx:Version` in the XMP metadata. The default stays `"1.0"`; an XRechnung hybrid states `"3.0"`.

### Changed
- `PDFEmbedder.embed` writes the MIME type of the embedded file as `text/xml` and adds `ModDate` to its `Params`.

### Fixed
- The CII parser reads the net unit price (BT-146) and its base quantity from the price without `TypeCode` when a line carries several, as the Factur-X EXTENDED profile allows.
- The embedded file MIME type was escaped twice (`application#2Fxml`).
- Docstring examples give `urn:cen.eu:en16931:2017` as the BT-24 value of the EN 16931 profile.

## [1.44.3] - 2027-01-01

No API change and no change to generated XML.

### Changed
- `run_check_no_internal_references` (CHECK_PUBLIC_HYGIENE) flags more citations of files that are not part of the public repositories.

## [1.44.2] - 2026-12-31

The same invoice gives the same XML as with 1.44.1. All new fields are on `EN16931PintInvoice` and its own classes.

### Added
- `EN16931PintInvoice.delivery` (`EN16931Delivery`): deliver-to party name, location identifier and address (BT-70, BT-71, BG-15, with `EN16931DeliveryAddress`), delivery terms and shipment.
- `EN16931PintInvoice.preceding_invoice_uuid` and `preceding_invoice_status_code`.
- `EN16931PintLineItem`: `origin_country_code` (BT-159), `period_start` and `period_end` (BT-134 / BT-135).
- `EN16931PintAllowanceCharge`: `exemption_reason_code` and `exemption_reason` of a document level allowance or charge.
- `EN16931PintAttachment.uuid`.
- `EN16931ExtendedUBLSerializer._complete_line` and `_add_to_item`, for a subclass that adds line elements.
- `EN16931ExtendedUBLParser._read_pint_details` (off by default) to read the fields above, with the `_read_pint_line` and `_read_pint_invoice` hooks.

### Changed
- `EN16931PintInvoice.line_items`, `allowances_charges` and `attachments` use the classes above. Instances of the parent classes are still accepted.
- The UBL writer places `AdditionalItemIdentification`, `ItemSpecificationDocumentReference` and `OriginCountry` in schema order inside `cac:Item`.

## [1.44.1] - 2026-12-31

An invoice with no party identifiers gives the same XML as with 1.44.0. Party identifiers that 1.44.0 left out of the XML are now written (see Changed).

### Added
- `EN16931Party.identifiers`, a list of `EN16931PartyIdentifier` with `scheme_id` or `scheme_name` (BT-29 / BT-46), written and read in UBL (`PartyIdentification/ID`) and CII (`ID`, or `GlobalID` when a scheme ID is set). Nothing is added when the list is empty.

### Changed
- `identifiers` moves from `EN16931ExtendedParty` to its base class `EN16931Party`; `EN16931ExtendedParty` keeps the field through inheritance. `EN16931UBLSerializer` and `EN16931CIISerializer` now write the identifiers of an `EN16931ExtendedParty`, which they left out. `EN16931ExtendedUBLSerializer` already wrote them, and its output is unchanged.
- `EN16931UBLParser` (and `EN16931ExtendedUBLParser` for any invoice model) and `EN16931CIIParser` read the party identifiers, which they ignored, so writing a parsed document again includes them. The `SEPA` entry (BT-90) is still read into the payment means.

## [1.44.0] - 2026-12-31

Existing serialisers write the same XML for the same invoice. Every change to the output is opt-in. A parsed document now keeps its legal registration identifier, so writing it again includes it.

### Added
- UBL serialiser settings for a subclass: decimals of line amounts, document level allowances and charges, and totals (`_line_amount_decimals`, `_allowance_amount_decimals`, `_total_amount_decimals`); type codes written as a `CreditNote` (`_credit_note_type_codes`, for example to add 261); VAT categories written without a rate (`_categories_without_rate` for lines and the VAT breakdown, `_allowance_categories_without_rate` for allowances and charges, for example to add `E`, which PINT AE and PINT OM require and EN 16931 rule BR-E-05 does not allow); `_omit_zero_prepaid_amount`.
- `EN16931PintInvoice`, a subclass of `EN16931ExtendedInvoice`: `invoice_type_code_name` (the `name` attribute of the type code), `exchange_rate` (`cac:TaxExchangeRate`) and the two party types below for `seller` and `buyer`. `EN16931ExtendedInvoice` keeps its fields.
- `EN16931ExtendedParty`, `EN16931ExtendedAddress` and `EN16931PartyIdentifier`: party identifiers with `schemeName` or `schemeID` (BT-29 / BT-46), a third address line (BT-162 / BT-163) and `CountrySubentityCode`.
- `TaxIdentifier.validate_om_vatin`.
- `EN16931Party.legal_registration_id` and `legal_registration_id_scheme` (BT-30 / BT-47), written and read in UBL (`PartyLegalEntity/CompanyID`) and CII (`SpecifiedLegalOrganization/ID`). Nothing is added when unset. A serialiser that overrides `_get_party_legal_entity_company_id` keeps precedence.

### Changed
- `EN16931UBLParser` and `EN16931CIIParser` read the legal registration identifier, which they ignored.
- `EN16931ExtendedUBLParser` reads `cbc:UUID` (`document_uuid`), which it ignored. It reads the new fields when its `_invoice_model` is `EN16931PintInvoice` or a subclass.

## [1.43.1] - 2026-12-31

### Fixed
- Schematron `<report>` rules were ignored. Only `svrl:failed-assert` was read, so a document that broke a report rule passed validation. `svrl:successful-report` findings are now read too, on both XSLT backends, in document order.
- **Documents that break a report rule now fail.** A report flagged `fatal` or `error` is an error; any other flag gives a warning. A report with no flag takes its severity from `role` (`information` and `warning` give a warning) and is otherwise an error. Rule sets with such rules include Factur-X / ZUGFeRD, where most are unflagged reports on elements and attributes that the profile does not use, and CIUS-RO (BR-RO-100, 101, 110, 111, 160, 170, 202 and 212).

## [1.43.0] - 2026-12-31

### Added
- `path_safety` module: `safe_path_segment()` validates an identifier before it is placed in a URL path or file name, and `resolve_within()` joins a file name to a directory and refuses any result outside it. Both raise the new `UnsafePathError`, which is both a `ValidationError` and a `ValueError`.

### Changed
- `BaseEInvoicingClient` refuses a request path containing a `.` or `..` segment, percent-encoded or not, before any network call.

## [1.42.4] - 2026-12-31

All additions are opt-in. The existing serialisers, parsers and models are unchanged.

### Added
- Rule sets from operator folders, for rules that may not be redistributed: `load_rules`, `run_rule_set`, `RuleSetRun`, `RuleMessage`, `rules_folder`, `rules_file`, `read_rules_version`, `RulesUnavailableError`. A missing folder, file or version gives `unavailable`, never a pass.
- `mcp-einvoicing-compile-rules` command and `compile_schematron`: compile `.sch` files into a rules folder. The SchXslt2 transpiler (MIT) is now shipped in the wheel.
- `find_unknown_fields`: reports unknown or misspelled input fields at any depth. Models still ignore them.
- `TaxIdentifier.validate_hr_oib` (ISO 7064 MOD 11,10) and `TaxIdentifier.validate_ro_cui` (format only, no check digit).
- `EN16931ExtendedInvoice` with `EN16931ExtendedUBLSerializer` and `EN16931ExtendedUBLParser`: `UBLExtensions`, `IssueTime`, `CopyIndicator`, `SellerContact`, item classification (BT-158), several notes, BT-8, BT-33, tax representative (BG-11) and attachments (BG-24). The CII serialiser writes none of these.
- `read_zip`: in-memory ZIP reading with path, symlink, entry count and size limits.

## [1.42.3] - 2026-12-31

### Fixed
- CII output follows the UN/CEFACT D16B schema. Any invoice with a seller VAT number failed it before.
  - Party, VAT breakdown and product elements are in the schema order.
  - The billing period (BT-73, BT-74) is `BillingSpecifiedPeriod`, and the preceding invoice (BT-25, BT-26) is `InvoiceReferencedDocument`, both in the header settlement.
  - `ChargeIndicator` holds a `udt:Indicator`, the line accounting reference (BT-133) holds an `ID`, and the project reference (BT-11) has the `Name` the schema requires.
  - `currencyID` is written only on `TaxTotalAmount`, as rule `CII-DT-031` requires.
- CII parser: charges, billing periods, preceding invoices and line accounting references are read from the schema positions. In documents from other systems, charges were read as allowances and the other values were dropped.
- CII: the rounding amount (BT-114) is written and read. The business process (BT-23) and the payment reference (BT-83) are read; they were only written.

### Changed
- The CII parser still reads the positions that versions up to 1.42.2 wrote, when the schema position is absent.

## [1.42.2] - 2026-12-30

### Fixed
- UBL and CII: unit prices and percentages are written in full, with at least two decimals. They were rounded to two, so a price of 0.0125 became 0.01.
- UBL and CII: quantities never use an exponent such as `1E+3`.
- UBL and CII: no VAT rate for category `O` (not subject to VAT), as rules `BR-O-05`, `BR-O-06` and `BR-O-07` require.
- UBL: a credit note no longer has a top-level `cbc:DueDate`, which its schema does not allow. The due date stays in `cbc:PaymentDueDate`.
- UBL: the project reference (BT-11) is written as `cac:ProjectReference`, or on a credit note as a supporting document with type code 50. It was written as a plain supporting document.
- UBL: the SEPA creditor identifier (BT-90) is written as the seller's `PartyIdentification` with scheme `SEPA`. It was written as the debited account (BT-91).
- CII: the creditor identifier, the mandate reference and the debited account are written and read. They were dropped.
- `SaxonSchematronValidator`: a validator created in a worker thread no longer aborts the process (exit code 99) when it is released or when the process ends.

### Changed
- Parsers read the VAT number only from a VAT registration (`TaxScheme` `VAT` in UBL, `schemeID` `VA` in CII). They took the first number found, which could be a company or tax number.
- Parsers raise `ValueError` when the issue date (BT-2) is missing. They used today's date.
- The UBL parser no longer takes any supporting document as the project reference.

### Added
- `EN16931Invoice.vat_accounting_currency_code` (BT-6) and `tax_total_in_accounting_currency` (BT-111), in UBL and CII.
- `EN16931PaymentMeans.debited_account_id` (BT-91).
- `_format_unit_price` on both serializers: override it for a platform that needs a fixed number of decimals.

## [1.42.1] - 2026-12-30

### Added
- `load_pem_signing_material` and `PEMSigningMaterial`: load a PEM private key with its certificate.
- `sign_data`: sign with an RSA or elliptic-curve key, from data or from a digest.
- `canonicalize_c14n11`: Canonical XML 1.1 for elements without inherited `xml:*` attributes.
- `TaxIdentifier.validate_sa_vat`: shape check for the Saudi VAT registration number.
- `EN16931UBLSerializer._credit_note_as_invoice`: opt-in to write type code 381 under an `Invoice` root. Default output is unchanged.

## [1.42.0] - 2026-12-30

### Added
- `BaseEInvoicingClient.request()` accepts `content`, a raw request body for platforms that take XML rather than JSON or form data.
- `TaxIdentifier.validate_gr_afm`: 9-digit shape check for the Greek tax registration number. No check digit is verified.

## [1.41.0] - 2026-12-08

### Security
- `ConfirmationGate`: two concurrent calls carrying the same confirmation token could both execute the action, for example submitting a document twice, because the token was only removed once the action had finished. `is_confirmed()` now validates and claims the token in one atomic step. Existing handlers get this protection without code changes.

### Changed
- `is_confirmed()` returns `True` at most once per token. After a failed or cancelled action the same token returns `awaiting_confirmation` again with a new token, so a retry needs a new confirmation.

### Added
- `ConfirmationGate.release()` and `ConfirmationStore.release()`: make a claimed token usable again, for handlers that know the action did not take place.
- `ConfirmationStore.claim()`: the atomic check-and-claim used by `is_confirmed()`.

## [1.40.0] - 2026-12-08

### Added
- `TaxIdentifier.validate_gln()`: GS1 Global Location Number check (13 digits, modulo-10 check digit), matching Peppol BIS Billing 3.1.0 rule `PEPPOL-COMMON-R040` for scheme `0088`.

### Changed
- Documentation: removed references to a "PINT-BE" format, which does not exist. Belgium uses Peppol BIS Billing.

## [1.39.0] - 2026-12-07

### Security
- `ConfirmationGate`: a confirmation token can now be bound to the call it was issued for. Until now `is_confirmed(token)` only checked that the token existed and had not expired, so a token issued for one gated tool, or for one set of arguments, also confirmed another. Tool handlers must pass `action=` and `payload=` to `is_confirmed()`, and `payload=` to `pending_response()`, to get this protection.

### Added
- `ConfirmationGate.is_confirmed()` accepts keyword-only `action`, `payload` and `summary`; `ConfirmationGate.pending_response()` accepts keyword-only `payload`; `ConfirmationStore.issue()` accepts `payload`. Only a SHA-256 digest of the payload is stored.
- `ConfirmationStore.matches()`: checks that a live token was issued for a given action, summary and payload.

### Changed
- `pending_response()` returns the supplied token again only when action, summary and payload all match; otherwise it issues a new one. It previously returned any live token under the new action and summary.
- `is_confirmed(token)` without `action` still works for tokens issued without a payload, but now rejects a token that was issued with one.

---

## [1.38.0] - 2026-12-07

### Added
- `BaseEInvoicingClient.request()` / `_request()` accept an optional `headers` mapping for request-specific headers such as a pagination token. Headers the client sets itself (`Authorization`, `Accept`, `Content-Type`, API key) are never replaced. The mapping is kept across the 401 and 429/503 retries.

---

## [1.37.0] - 2026-11-30

### Added
- `EN16931UBLSerializer._get_party_tax_schemes(party)`: opt-in hook returning the `(company_id, tax_scheme_code)` pairs emitted as `cac:PartyTaxScheme`. A country subclass can now emit a non-VAT tax registration (for example PINT AE's seller TIN under `TaxScheme/ID` `TIN`, IBT-032), several registrations on one party, or none. The default returns `[(vat_id, "VAT")]` when `vat_id` is set and `[]` otherwise, so existing output is unchanged.

---

## [1.36.0] - 2026-11-21

### Added
- `audit.run_check_core_coverage()` gains an optional `out_of_scope_modules={module_path: reason}` parameter. A package can declare a whole core sub-module outside its scope (for example `mcp_einvoicing_core.peppol` for a package with no Peppol leg) and receives one `[OUT_OF_SCOPE]` finding per module, with the reason and the unused-symbol count, instead of one `[MISSING]` warning per symbol. An empty reason raises `ValueError`. The default is unchanged, so existing callers are unaffected.

---

## [1.35.0] - 2026-11-17

### Changed
- The bundled, compiled CEN EN 16931 base Schematron (`en16931_base_schematron_validator()`) is now built from the CEN EN 16931 validation artefacts 1.3.17 (UBL, released 2026-10-09) instead of the 1.3.15-era copy distributed inside the Peppol BIS 3.0.20 bundle. Rule changes visible to callers: `BR-CO-25` is no longer emitted (retired upstream in 1.3.16), `BR-AF-01..10` and `BR-AG-01..10` are replaced by `BR-IG-01..10` and `BR-IP-01..10`, and `UBL-SR-56`, `UBL-SR-57`, `UBL-SR-58`, `UBL-SR-59` are added. Provenance, licence notice and the compile script are updated accordingly.
- The EN 16931 code-list reference copies are unchanged (they are deployer-supplied and not bundled); the code lists v18, EAS v17 and VATEX v9 effective 2026-11-15 are available as the vendored registry workbooks.

---

## [1.31.0] - 2026-09-07

### Added
- `models.py`: `TaxIdentifier.validate_in_gstin()` — format-only validation of an
  Indian GSTIN (GST Identification Number), added ahead of the `mcp-einvoicing-in`
  country package's own scaffolding, per its Step 0.5 core-reuse check. Confirmed
  directly against GSTN's FORM GST INV-01 schema v1.1: total length (15) and the
  digits-first-two/alphanumeric shape. The full state-code + PAN + entity-code +
  check-character structural breakdown, and any check-digit algorithm, are not
  confirmed by any locally supplied NIC/GSTN document, so this validator does not
  assert either — see the method's docstring.

### Deferred
- `TaxIdentifier.validate_in_pan()` was planned alongside `validate_in_gstin()` but
  is **not** added in this release: the only staged local document mentions PAN
  once, in passing, with no length, character-class, or check-digit fact confirmed.
  Tracked in `gaps_registry.toml` as `core.tax_id.in_pan` (unresolved).

---

## [1.28.0] - 2026-08-31

### Fixed
- `exceptions.py`: `PlatformError` now accepts and stores an optional
  `response_body: bytes | None` (default `None`, fully backward-compatible —
  every existing call site uses keyword args). `http_client.py`'s
  `_extract_platform_error()` populates it from `response.content`. Previously
  the raw error body was discarded after `_parse_error_body()` extracted a
  summary `message`/`error_code`, so a country adapter's own re-parse of a
  platform-specific error schema (e.g. mcp-ksef-pl's `_raise_ksef_error`,
  which keys on `exc.response_body`) was unreachable dead code — `PlatformError`
  never set that attribute, so `hasattr(exc, "response_body")` was always
  `False`. Surfaced during the KSeF v2.7.1 delta review (PL-ERR-1).

---

## [1.27.0] - 2026-08-31

### Added
- `xml_utils.py`: `sanitize_xml_text()` and `DiscouragedCharacterError` — strip
  or reject W3C XML 1.0 Appendix C "discouraged" code points (C1 controls +
  DEL, U+007F-U+009F; noncharacters U+FDD0-U+FDEF and U+nFFFE/U+nFFFF in every
  plane) before a field value is embedded via `xml_escape()`. These code
  points pass the Char production and XSD validation, so `xml_escape()` alone
  does not filter them, but a receiving platform can enforce a stricter policy
  and reject an otherwise schema-valid document. Opt-in and additive; no
  effect on existing callers. Surfaced by the KSeF API v2.4.0 discouraged-
  Unicode rejection (PRD since 2026-07-16); see PL-DISC-1 for the consuming change.

---

## [1.25.0] - 2026-08-29

### Added
- `en16931.py`: `EN16931Invoice.document_uuid` — optional field emitted as
  `<cbc:UUID>`, a sibling immediately after `<cbc:ID>` in UBL 2.1 output.
  Several Peppol jurisdiction CIUS profiles mandate a document UUID (e.g.
  PINT AE BTAE-07, PINT-SG BT-SG-003); previously each country package had
  no core hook to emit it. `None` by default, so existing packages that
  never set it produce byte-identical output to before this change.
- `wire_formats.py`: `EN16931UBLSerializer._emit_item_price_extension`
  (default `False`) — an opt-in flag for country subclasses that must emit
  `cac:ItemPriceExtension` per invoice line (line net amount + line VAT
  amount, and the line VAT amount, as a sibling of `cac:Price`). Not part of
  base EN 16931 or generic Peppol BIS 3.0 — confirmed absent from the BE,
  DE, IT, PL, ES, SG, FR specs vendored in this workspace; present only in
  PINT AE's jurisdiction rules (ibr-104-ae/ibr-194-ae). Base behavior is
  unchanged for every package that doesn't opt in.

### Fixed
- `audit.py`: `_read_core_version_spec` (CHECK 4) no longer matches a prose
  comment line that happens to contain the substring `"mcp-einvoicing-core"`
  when it precedes the real dependency-array entry — it now only matches
  lines that are themselves a TOML string literal starting with the package
  name. Both `mcp-invoicenow-sg` and `mcp-einvoicing-ae` carry an explanatory
  comment directly above their dependency line and were hitting this bug,
  rendering a garbled "declared range" in their audit reports.

---

## [1.23.0] - 2026-08-27

### Added
- `ubl_documents.py`: new `BaseUBLDocument` model — a shared envelope
  (`document_id`, `issue_date`, `customization_id`, `profile_id`, `sender`/
  `receiver` as `PeppolParticipantId`) for non-invoice UBL/Peppol document
  families (Peppol Ordering: Order, OrderResponse, OrderChange,
  OrderCancellation, OrderAgreement, Invoice Response, and jurisdiction
  extensions such as Singapore IMDA's Order Balance). Explicitly outside the
  canonical invoice tree (`InvoiceDocument`/`EN16931Invoice`) per CLAUDE.md —
  never subclass one for the other. Resolves the `mcp-invoicenow-sg`
  (Singapore) roadmap item SG-INV-2. Additive, non-breaking.

---

## [1.20.1] - 2026-08-25

### Changed
- `en16931.py`: verified the full EN 16931 semantic model (BT-1 through
  BT-161, BG-1 through BG-32) against NF EN 16931-1:2017+A1:2019 (AFNOR),
  Article 6.3, Tableau 2. No mislabeled BT number was found. Lifted the
  `[Inference]` disclaimer on the module docstring to
  `[Verified against NF EN 16931-1:2017+A1:2019 §6.3]` and added an explicit
  coverage statement of the optional BTs/BGs this module deliberately omits.

### Added
- `tests/test_en16931_bt_mapping.py`: regression test pinning each
  `en16931.py` field's declared BT reference, so an edit to a
  `Field(description=...)` string cannot silently drift the field -> BT
  mapping.

---

## [1.19.0] - 2026-08-22

### Added
- Initial changelog. Prior release history is recorded in the Git tags and
  GitHub Releases for this repository.
