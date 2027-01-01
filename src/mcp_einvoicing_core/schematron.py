"""Document validation ABCs and Schematron XSLT implementation.

Public API
----------
BaseStructuredValidator
    Abstract base class for all document validators. Extend this for any
    schema format: XSD, JSON Schema, CSV, SVRL, or proprietary rule engines.
    All implementations return ``ValidationResult`` so callers handle findings
    uniformly regardless of the underlying schema format.

ValidationMessage, ValidationResult
    Shared result types returned by every BaseStructuredValidator implementation.

SchematronValidator
    Concrete XSLT 1.0 / SVRL implementation for EN 16931, Peppol, XRechnung.
    Country packages subclass it and supply their own stylesheet path.

SaxonSchematronValidator
    Concrete XSLT 2.0/3.0 / SVRL implementation backed by Saxon-HE (``saxonche``,
    optional extra: ``mcp-einvoicing-core[xslt2]``). Some Schematron-derived
    stylesheets (notably the FNFE-MPE Factur-X 1.08 / ZUGFeRD rules) use XPath
    2.0 constructs (``every ... satisfies``, ``string-join``, ``cast as``) that
    ``lxml``/``libxslt`` (XSLT 1.0 only) cannot compile — this is the gap
    tracked as DE-XSLT2-1 / FR-XSLT2-1.

get_xslt_version, load_schematron_validator
    ``get_xslt_version()`` reads the ``version`` attribute off a stylesheet's
    root element. ``load_schematron_validator()`` uses it to auto-dispatch to
    ``SchematronValidator`` (1.x) or ``SaxonSchematronValidator`` (2.x/3.x+).
    Country packages keep their own stylesheet-key → path map and call this
    factory with the resolved path — core does not know about country-specific
    keys.

Usage in a country package:

    from mcp_einvoicing_core.schematron import SchematronValidator, ValidationResult

    _STYLESHEET_MAP: dict[str, Path] = {
        "en16931_cii": RESOURCES_DIR / "EN16931-CII-validation.xslt",
        "xrechnung_cii": RESOURCES_DIR / "XRechnung-CII-validation.xslt",
    }

    class DESchematronValidator(SchematronValidator):
        def __init__(self, stylesheet_key: str) -> None:
            path = _STYLESHEET_MAP.get(stylesheet_key)
            if path is None:
                raise ValueError(f"Unknown stylesheet key: {stylesheet_key!r}")
            super().__init__(path)

Auto-dispatch usage (XSLT 1.0 and 2.0+ stylesheets in the same map):

    from mcp_einvoicing_core.schematron import load_schematron_validator

    def get_validator(stylesheet_key: str) -> BaseStructuredValidator:
        path = _STYLESHEET_MAP[stylesheet_key]
        return load_schematron_validator(path)

SVRL namespace: http://purl.oclc.org/dsdl/svrl
Skeleton Schematron: https://github.com/Schematron/schematron
"""

from __future__ import annotations

import ctypes
import logging
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree

from mcp_einvoicing_core.xml_utils import _parse_untrusted, safe_parser

logger = logging.getLogger(__name__)

_XSL_NS = "http://www.w3.org/1999/XSL/Transform"
_SVRL_NS = "http://purl.oclc.org/dsdl/svrl"
_SVRL_NSMAP = {"svrl": _SVRL_NS}
#: Namespaces a stylesheet declares for itself rather than for the documents it checks.
_TOOLING_NAMESPACES = frozenset(
    {
        _XSL_NS,
        _SVRL_NS,
        "http://purl.oclc.org/dsdl/schematron",
        "http://www.w3.org/2001/XMLSchema",
        "http://www.w3.org/2001/XMLSchema-instance",
        "http://www.w3.org/2005/xpath-functions",
        "http://saxon.sf.net/",
    }
)
# ``role`` values read as a severity on a <report> that has no ``flag``.
_ROLE_SEVERITIES = frozenset({"fatal", "error", "warning", "warn", "information", "info"})


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class ValidationMessage:
    """Single finding returned by a Schematron rule.

    severity: "error" | "fatal" | "warning" | "info"
    rule_id:  Rule identifier (e.g. "BR-DE-1", "BR-S-08", "PEPPOL-EN16931-R004")
    location: XPath expression locating the failing node in the source document
    text:     Human-readable failure message from <svrl:text>
    """

    severity: str
    rule_id: str
    location: str
    text: str


@dataclass
class ValidationResult:
    """Aggregated result of a full Schematron validation run.

    is_valid: True when no error-severity or fatal-severity findings were raised.
    profile:  Profile name / stylesheet key set by the caller (informational).
    syntax:   Syntax variant ("CII", "UBL", …) set by the caller (informational).
    """

    is_valid: bool
    errors: list[ValidationMessage] = field(default_factory=list)
    warnings: list[ValidationMessage] = field(default_factory=list)
    profile: str = ""
    syntax: str = ""

    def to_dict(self) -> dict:
        """Return a plain dict suitable for MCP tool responses."""
        return {
            "is_valid": self.is_valid,
            "profile": self.profile,
            "syntax": self.syntax,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "errors": [vars(e) for e in self.errors],
            "warnings": [vars(w) for w in self.warnings],
        }


def _refused(rule_id: str, text: str, profile: str, syntax: str) -> ValidationResult:
    """An invalid result with one finding, for a document that was not checked."""
    return ValidationResult(
        is_valid=False,
        errors=[ValidationMessage(severity="error", rule_id=rule_id, location="/", text=text)],
        profile=profile,
        syntax=syntax,
    )


def _stylesheet_text(path: Path) -> bytes | None:
    """The stylesheet as UTF-8, to tell which namespaces its rules can name.

    None when that cannot be told: the file is not readable as XML, it takes
    rules from other files, or it declares no namespace of a document.
    """
    try:
        tree = etree.parse(str(path), safe_parser())
    except (OSError, etree.XMLSyntaxError):
        return None
    if next(tree.getroot().iter(f"{{{_XSL_NS}}}import", f"{{{_XSL_NS}}}include"), None) is not None:
        return None
    declared = {uri for element in tree.getroot().iter("*") for uri in element.nsmap.values()}
    if declared <= _TOOLING_NAMESPACES:
        return None
    return etree.tostring(tree, encoding="utf-8")


def _mentions(stylesheet: bytes, root: etree._Element) -> bool:
    """Whether the stylesheet names the namespace of *root*, or *root* itself without one."""
    name = etree.QName(root)
    if name.namespace:
        return name.namespace.encode("utf-8") in stylesheet
    unprefixed = rb"(?<![\w:.-])" + re.escape(name.localname.encode("utf-8")) + rb"(?![\w:.-])"
    return re.search(unprefixed, stylesheet) is not None


def _read_document(
    document: bytes,
    profile: str,
    syntax: str,
    expected_roots: frozenset[str] = frozenset(),
    stylesheet: bytes | None = None,
) -> etree._Element | ValidationResult:
    """Parse *document* for a validator, or return the result that refuses it."""
    try:
        root = _parse_untrusted(document, huge_tree=True)
    except (etree.XMLSyntaxError, ValueError) as exc:
        return _refused("XML-PARSE", str(exc), profile, syntax)
    if expected_roots and root.tag not in expected_roots:
        expected = ", ".join(sorted(expected_roots))
        return _refused(
            "UNEXPECTED-ROOT",
            f"The root element is {root.tag}; expected one of: {expected}.",
            profile,
            syntax,
        )
    # Rules cannot name a root that their stylesheet never mentions. Generic rules
    # may still fire on such a document, so this is not left to them.
    if not expected_roots and stylesheet is not None and not _mentions(stylesheet, root):
        return _refused(
            "UNEXPECTED-ROOT",
            f"The root element is {root.tag}; the rule set is not written for it.",
            profile,
            syntax,
        )
    return root


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


class BaseStructuredValidator(ABC):
    """Abstract base class for all document structure validators.

    Concrete implementations cover different schema and validation formats:

    - ``SchematronValidator`` — XSLT 1.0 Schematron / SVRL
      (EN 16931, Peppol BIS 3.0, XRechnung, PINT-*)
    - ``SaxonSchematronValidator`` — XSLT 2.0/3.0 Schematron / SVRL, via Saxon-HE
      (FNFE-MPE Factur-X 1.08 / ZUGFeRD; optional ``[xslt2]`` extra)
    - [Future] XSDValidator — XML Schema Definition
      (DE ZUGFeRD, IT FatturaPA, PL KSeF FA(3))
    - [Future] JSONSchemaValidator — JSON Schema Draft 2020-12
      (MY MyInvois, IN GSTN e-invoice, SA ZATCA Phase 2 clearance payload)
    - [Future] HybridValidator — JSON envelope + embedded XML
      (SA ZATCA UBL inside JSON, EG ETA)

    All implementations return ``ValidationResult`` so callers can handle
    findings uniformly regardless of the underlying schema format.

    The ``validate()`` contract requires that the method never raise —
    parsing failures and schema errors must be captured as findings inside
    the returned ``ValidationResult``.
    """

    @abstractmethod
    def validate(
        self,
        document: bytes,
        *,
        profile: str = "",
        syntax: str = "",
    ) -> ValidationResult:
        """Validate *document* bytes and return structured findings.

        Args:
            document: Raw document bytes (XML, JSON, or other format).
            profile: Profile label to embed in the result (e.g. ``"EN_16931"``).
                     Not used in validation logic — informational only.
            syntax:  Syntax variant label (e.g. ``"CII"``, ``"UBL"``, ``"JSON"``).
                     Not used in validation logic — informational only.

        Returns:
            ``ValidationResult`` with ``is_valid``, ``errors``, and ``warnings``.
            Never raises — XML/JSON parse errors appear as error-severity findings.
        """


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------


class SchematronValidator(BaseStructuredValidator):
    """Apply a Schematron XSLT stylesheet to an XML document and parse SVRL.

    The stylesheet must be a pre-compiled Skeleton Schematron XSLT 1.0 file.
    Stylesheets are loaded once on construction and reused for all calls to
    validate(), so construct one instance per stylesheet and keep it alive.

    validate() never raises — XML parse errors are captured as error-severity
    ValidationMessages so callers receive a uniform ValidationResult in all cases.

    Subclassing:
        Country packages typically subclass to add a stylesheet key map:

            class MyValidator(SchematronValidator):
                def __init__(self, key: str) -> None:
                    super().__init__(_MAP[key])

        They may also override _parse_svrl() to handle non-standard SVRL extensions.
    """

    def __init__(
        self, stylesheet_path: Path | str, *, expected_roots: Iterable[str] | None = None
    ) -> None:
        """Load and compile a Schematron XSLT stylesheet.

        Args:
            stylesheet_path: Path to the pre-compiled XSLT stylesheet file.
            expected_roots: Root elements the rule set is written for, as
                ``{namespace}name`` (or ``name`` without a namespace). Any other
                root gives an ``UNEXPECTED-ROOT`` error. Without it, only a root
                that the stylesheet never mentions (by namespace, or by name
                without one) is refused.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If lxml cannot parse the XSLT.
        """
        path = Path(stylesheet_path)
        if not path.exists():
            raise FileNotFoundError(
                f"Schematron stylesheet not found: {path}. "
                "Run the package's download-rules command to fetch official artefacts."
            )
        try:
            self._transform = etree.XSLT(etree.parse(str(path), safe_parser(load_dtd=True)))
        except etree.XSLTParseError as exc:
            raise ValueError(f"Failed to parse Schematron stylesheet {path}: {exc}") from exc
        self._stylesheet_path = path
        self._expected_roots = frozenset(expected_roots or ())
        self._stylesheet_text = _stylesheet_text(path)

    def validate(
        self, xml_bytes: bytes, *, profile: str = "", syntax: str = ""
    ) -> ValidationResult:
        """Validate xml_bytes against the Schematron stylesheet.

        Args:
            xml_bytes: Raw XML document bytes (UTF-8 or with XML declaration).
            profile:   Profile label to embed in the returned ValidationResult
                       (e.g. "EN_16931").  Not used in validation logic.
            syntax:    Syntax label to embed in the result (e.g. "CII", "UBL").

        Returns:
            ValidationResult with is_valid, errors, warnings, profile, syntax.
            Never raises — XML parse errors appear as "error"-severity findings.
        """
        doc = _read_document(
            xml_bytes, profile, syntax, self._expected_roots, self._stylesheet_text
        )
        if isinstance(doc, ValidationResult):
            return doc

        try:
            result = self._parse_svrl(self._transform(doc))
        except Exception as exc:
            return _refused("XSLT-RUNTIME", f"XSLT transform failed: {exc}", profile, syntax)
        result.profile = profile
        result.syntax = syntax
        return result

    def _parse_svrl(self, svrl_doc: etree._XSLTResultTree) -> ValidationResult:
        """Parse SVRL output into a ValidationResult.

        Iterates <svrl:failed-assert> and <svrl:successful-report> elements in
        document order.  The flag attribute determines severity: "fatal" and
        "error" (also the default) → errors list; everything else → warnings.
        A report with no flag takes its severity from ``role`` when that names one.

        Override in subclasses to handle non-standard SVRL extensions.
        """
        return _extract_svrl_findings(svrl_doc)


def _extract_svrl_findings(svrl_root: etree._Element) -> ValidationResult:
    """Shared SVRL-to-ValidationResult logic used by every XSLT backend.

    A finding is a <svrl:failed-assert> (a Schematron <assert> that does not
    hold) or a <svrl:successful-report> (a <report> that does). Both are read,
    in document order. The flag attribute determines severity: "fatal" and
    "error" → errors list; everything else → warnings. A finding with no flag
    is an error, except a report whose ``role`` names a severity: reports are
    also used for information notes, marked by ``role`` alone.
    """
    errors: list[ValidationMessage] = []
    warnings: list[ValidationMessage] = []

    for finding in svrl_root.xpath(
        "//svrl:failed-assert | //svrl:successful-report", namespaces=_SVRL_NSMAP
    ):
        flag = finding.get("flag")
        if not flag and finding.tag == f"{{{_SVRL_NS}}}successful-report":
            role = (finding.get("role") or "").lower()
            flag = role if role in _ROLE_SEVERITIES else None
        flag = (flag or "error").lower()
        rule_id = finding.get("id") or ""
        location = finding.get("location") or ""
        text_el = finding.find(f"{{{_SVRL_NS}}}text")
        text = (text_el.text or "").strip() if text_el is not None else ""

        msg = ValidationMessage(severity=flag, rule_id=rule_id, location=location, text=text)
        if flag in ("error", "fatal"):
            errors.append(msg)
        else:
            warnings.append(msg)

    # Every matched rule context is reported as a fired-rule. With none, the
    # rule set did not look at this document, which must not read as a pass.
    if not errors and not svrl_root.xpath("//svrl:fired-rule", namespaces=_SVRL_NSMAP):
        errors.append(_no_rule_fired())

    return ValidationResult(is_valid=len(errors) == 0, errors=errors, warnings=warnings)


def _no_rule_fired() -> ValidationMessage:
    return ValidationMessage(
        severity="error",
        rule_id="NO-RULE-FIRED",
        location="/",
        text="No rule applies to this document: it is not the kind the rule set checks.",
    )


def _parse_svrl_text(svrl_text: str) -> ValidationResult:
    """Parse SVRL XML text (as returned by a string-based XSLT engine) into a ValidationResult."""
    if not svrl_text.strip():
        return ValidationResult(is_valid=False, errors=[_no_rule_fired()])

    try:
        svrl_root = etree.fromstring(svrl_text.encode("utf-8"), safe_parser())
    except etree.XMLSyntaxError as exc:
        return ValidationResult(
            is_valid=False,
            errors=[
                ValidationMessage(
                    severity="error", rule_id="SVRL-PARSE", location="/", text=str(exc)
                )
            ],
        )

    return _extract_svrl_findings(svrl_root)


# ---------------------------------------------------------------------------
# XSLT 2.0/3.0 backend (Saxon-HE via saxonche) — DE-XSLT2-1 / FR-XSLT2-1
# ---------------------------------------------------------------------------


def get_xslt_version(stylesheet_path: Path | str) -> str:
    """Return the ``version`` attribute on an XSLT stylesheet's root element.

    Defaults to ``"1.0"`` when the file cannot be read or the attribute is
    absent, matching XSLT's own default-version behaviour.
    """
    try:
        root = etree.parse(str(stylesheet_path), safe_parser()).getroot()
    except (OSError, etree.XMLSyntaxError) as exc:
        logger.warning("Could not read XSLT version from %s: %s", stylesheet_path, exc)
        return "1.0"
    return root.get("version") or "1.0"


_saxon_lock = threading.Lock()
_saxon_started = False


def _keep_saxon_running() -> None:
    """Create one Saxon processor that lives until the process ends.

    When the last processor is freed, Saxon shuts its runtime down. Doing that on
    another thread than the one that started it aborts the whole process (exit
    code 99), including at interpreter exit. Servers that run tools in worker
    threads hit this. The extra reference means the processor is never freed.
    """
    global _saxon_started
    from saxonche import PySaxonProcessor  # type: ignore[import-not-found]

    with _saxon_lock:
        if not _saxon_started:
            processor = PySaxonProcessor(license=False)
            ctypes.pythonapi.Py_IncRef(ctypes.py_object(processor))
            _saxon_started = True


class SaxonSchematronValidator(BaseStructuredValidator):
    """XSLT 2.0/3.0 Schematron validator backed by Saxon-HE via ``saxonche``.

    Use this for Schematron-derived stylesheets that use XPath 2.0+ constructs
    (``every ... satisfies``, ``string-join``, ``cast as``) which ``lxml``/
    ``libxslt`` (XSLT 1.0 only) cannot compile — e.g. the FNFE-MPE Factur-X
    1.08 / ZUGFeRD rule sets (DE-XSLT2-1, FR-XSLT2-1).

    Requires the optional ``saxonche`` extra:
        pip install mcp-einvoicing-core[xslt2]

    The import is deferred to construction so that packages which never need
    XSLT 2.0 validation do not need ``saxonche`` installed.
    """

    def __init__(
        self, stylesheet_path: Path | str, *, expected_roots: Iterable[str] | None = None
    ) -> None:
        """Load and compile an XSLT 2.0/3.0 Schematron stylesheet.

        Args:
            stylesheet_path: Path to the pre-compiled XSLT stylesheet file.
            expected_roots: Root elements the rule set is written for, as in
                ``SchematronValidator``.

        Raises:
            FileNotFoundError: If the file does not exist.
            ImportError: If ``saxonche`` is not installed.
            ValueError: If Saxon cannot compile the stylesheet.
        """
        path = Path(stylesheet_path)
        if not path.exists():
            raise FileNotFoundError(f"Schematron stylesheet not found: {path}.")

        try:
            from saxonche import PySaxonProcessor
        except ImportError as exc:
            raise ImportError(
                f"Stylesheet {path.name} requires XSLT 2.0/3.0 support (Saxon-HE). "
                "Install the optional extra with: pip install mcp-einvoicing-core[xslt2]"
            ) from exc

        _keep_saxon_running()
        # PySaxonProcessor is created once per validator; it holds the compiled
        # XSLT executable, which is reused across validate() calls.
        self._proc = PySaxonProcessor(license=False)
        xslt_processor = self._proc.new_xslt30_processor()
        try:
            self._executable = xslt_processor.compile_stylesheet(stylesheet_file=str(path))
        except Exception as exc:
            raise ValueError(f"Failed to compile XSLT stylesheet {path}: {exc}") from exc
        if self._executable is None:
            raise ValueError(f"Saxon returned no compiled executable for stylesheet {path}.")
        self._stylesheet_path = path
        self._expected_roots = frozenset(expected_roots or ())
        self._stylesheet_text = _stylesheet_text(path)

    def validate(self, document: bytes, *, profile: str = "", syntax: str = "") -> ValidationResult:
        """Validate document bytes against the compiled XSLT 2.0/3.0 stylesheet.

        Never raises — XML parse errors and Saxon transform errors are
        captured as error-severity ValidationMessages.
        """
        root = _read_document(
            document, profile, syntax, self._expected_roots, self._stylesheet_text
        )
        if isinstance(root, ValidationResult):
            return root

        # Saxon gets the parsed tree written out again, never the received bytes,
        # so that it reads no declaration and no encoding of the sender's choice.
        try:
            xdm_input = self._proc.parse_xml(
                xml_text=etree.tostring(root, encoding="unicode", with_tail=False)
            )
        except Exception as exc:
            return _refused("XML-PARSE", str(exc), profile, syntax)

        try:
            svrl_text = self._executable.transform_to_string(xdm_node=xdm_input)
        except Exception as exc:
            return ValidationResult(
                is_valid=False,
                errors=[
                    ValidationMessage(
                        severity="error",
                        rule_id="XSLT-RUNTIME",
                        location="/",
                        text=f"Saxon XSLT transform failed: {exc}",
                    )
                ],
                profile=profile,
                syntax=syntax,
            )

        result = _parse_svrl_text(svrl_text or "")
        result.profile = profile
        result.syntax = syntax
        return result


def load_schematron_validator(
    stylesheet_path: Path | str, *, expected_roots: Iterable[str] | None = None
) -> BaseStructuredValidator:
    """Return the right Schematron backend for *stylesheet_path*, auto-detected.

    Reads the ``version`` attribute on the XSLT root and dispatches to
    ``SchematronValidator`` (XSLT 1.0, via lxml/libxslt) for ``version="1.x"``,
    or ``SaxonSchematronValidator`` (XSLT 2.0+, via Saxon-HE) otherwise.

    Country packages keep their own stylesheet-key → path map; this factory
    only needs the resolved path. ``expected_roots`` is passed to the backend.

    Raises:
        FileNotFoundError: If the stylesheet file does not exist.
        ImportError: If an XSLT 2.0+ stylesheet is requested without the
            optional ``saxonche`` extra installed.
        ValueError: If the stylesheet cannot be compiled by either backend.
    """
    version = get_xslt_version(stylesheet_path)
    if version.startswith("1."):
        return SchematronValidator(stylesheet_path, expected_roots=expected_roots)
    return SaxonSchematronValidator(stylesheet_path, expected_roots=expected_roots)


# ---------------------------------------------------------------------------
# Abstract bases for non-Schematron validation families
# ---------------------------------------------------------------------------


class BaseXSDValidator(BaseStructuredValidator):
    """Abstract base for XML Schema Definition validators.

    Country packages subclass this for XSD-based format validation:
    ZUGFeRD (DE), FatturaPA (IT), KSeF FA(3) (PL), and any format
    that ships an official XSD rather than a Schematron ruleset.

    Implementors must supply a ``validate()`` method that parses the XSD
    once on construction and reuses it for all calls.

    Usage:
        class FatturaPAXSDValidator(BaseXSDValidator):
            def __init__(self, xsd_path: Path) -> None:
                self._schema = etree.XMLSchema(etree.parse(str(xsd_path), safe_parser()))

            def validate(self, document: bytes, *, profile: str = "", syntax: str = "") -> ValidationResult:
                ...
    """


class _KnownURLResolver(etree.Resolver):
    """Resolve a fixed map of ``xs:import``/``xs:include`` URLs to local files.

    Used by ``XSDValidator``'s optional ``known_imports`` (v1.32.0, CORE-7)
    for schema sets that ``xs:import`` each other by an absolute URL that
    does not resolve offline (e.g. SAT's CFDI schemas import
    ``http://www.sat.gob.mx/...`` catalogue/type XSDs by URL). Mirrors
    ``digital_signature._SATIncludeResolver``'s known-URL-to-local-file
    pattern. Any URL not in the map falls through to lxml's default
    resolution, which the parser's ``no_network=True`` then blocks, exactly
    as before this hook existed.
    """

    def __init__(self, known: dict[str, str]) -> None:
        super().__init__()
        self._known = known

    def resolve(self, url: str, pubid: object, context: object) -> object:  # type: ignore[override]
        if url in self._known:
            return self.resolve_filename(self._known[url], context)  # type: ignore[attr-defined]
        return None


class XSDValidator(BaseXSDValidator):
    """Generic concrete XSD validator: loads one schema, validates any document.

    For formats that need only stock XML Schema validation with no
    format-specific behaviour (e.g. no multi-schema resolution). Country
    packages with more elaborate needs (custom error mapping, non-XSD
    schema families) should still subclass `BaseXSDValidator` directly, as
    documented above.

    Usage:
        validator = XSDValidator(RESOURCES_DIR / "my-format.xsd")
        result = validator.validate(xml_bytes, profile="my-format")

        # Schema xs:imports another schema by a URL that doesn't resolve offline:
        validator = XSDValidator(
            RESOURCES_DIR / "cfdv40.xsd.xml",
            known_imports={
                "http://www.sat.gob.mx/sitio_internet/cfd/catalogos/catCFDI.xsd":
                    str(RESOURCES_DIR / "catCFDI.xsd"),
            },
        )
    """

    def __init__(
        self, xsd_path: Path | str, *, known_imports: dict[str, str] | None = None
    ) -> None:
        """Load and compile an XSD schema.

        Args:
            xsd_path: Path to the entry-point XSD file.
            known_imports: Optional map of ``xs:import``/``xs:include`` URL to
                local file path, for schema sets that reference each other by
                an absolute URL that does not resolve offline. Added v1.32.0
                (CORE-7) so this no longer requires a package-local subclass
                of `BaseXSDValidator` duplicating this class's `validate()`
                method.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If lxml cannot parse the XSD.
        """
        path = Path(xsd_path)
        if not path.exists():
            raise FileNotFoundError(f"XSD schema not found: {path}.")
        parser = safe_parser(load_dtd=True)
        if known_imports:
            parser.resolvers.add(_KnownURLResolver(known_imports))
        try:
            self._schema = etree.XMLSchema(etree.parse(str(path), parser))
        except etree.XMLSchemaParseError as exc:
            raise ValueError(f"Failed to parse XSD schema {path}: {exc}") from exc
        self._xsd_path = path

    def validate(self, document: bytes, *, profile: str = "", syntax: str = "") -> ValidationResult:
        """Validate *document* bytes against the XSD schema.

        Never raises — XML parse errors and schema violations both appear
        as error-severity `ValidationMessage`s.
        """
        doc = _read_document(document, profile, syntax)
        if isinstance(doc, ValidationResult):
            return doc

        if self._schema.validate(doc):
            return ValidationResult(is_valid=True, profile=profile, syntax=syntax)

        errors = [
            ValidationMessage(
                severity="error",
                rule_id="XSD",
                location=f"line {entry.line}",
                text=entry.message,
            )
            for entry in self._schema.error_log
        ]
        return ValidationResult(is_valid=False, errors=errors, profile=profile, syntax=syntax)


class BaseJSONValidator(BaseStructuredValidator):
    """Abstract base for JSON Schema validators.

    Country packages subclass this for JSON-based e-invoicing formats:
    MyInvois (MY), GSTN e-invoice (IN), ZATCA Phase 2 (SA), ETA (EG),
    and any format whose canonical schema is expressed in JSON Schema.

    Implementors must supply a ``validate()`` method that loads the JSON
    Schema once on construction and reuses it for all calls.

    Usage:
        class ZATCAJSONValidator(BaseJSONValidator):
            def __init__(self, schema_path: Path) -> None:
                self._schema = json.loads(schema_path.read_text())

            def validate(self, document: bytes, *, profile: str = "", syntax: str = "") -> ValidationResult:
                ...
    """
