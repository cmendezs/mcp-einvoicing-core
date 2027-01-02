"""
Shared HTTP client for mcp-einvoicing-core.

Extracted and generalised from mcp-facture-electronique-fr (config.py + clients/*.py).

The FR package uses OAuth2 client_credentials for both FlowClient and DirectoryClient.
IT does not use HTTP at all (local processing only).
Future countries:
  Belgium/Poland (Peppol)     → OAuth2 or API-key against Access Point
  Germany (XRechnung)         → mTLS certificate (AuthMode.MTLS)
  Spain (FACeB2B / AEAT)      → mTLS certificate (same)
  Poland (KSeF)               → Bearer token (session-based, not client_credentials)

[DECISION: TokenCache is extracted verbatim from FR config.py. It is generic enough
 (any Bearer token with expires_in) to serve future countries.]

[DECISION: The base client supports OAUTH2_CLIENT_CREDENTIALS, NONE, BEARER_TOKEN,
 MTLS, JWS, and API_KEY (v1.32.0). API_KEY covers the dominant auth shape for a
 vendor that issues one opaque key or token expected verbatim in a header (see
 APIKeyConfig) — the shape most Model C intermediaries (Mexican PACs, Indian GSPs) use.
 A vendor needing a
 query-param key or a multi-step login exchange still needs a subclass overriding
 _get_headers().]
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import ssl
import tempfile
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings

from mcp_einvoicing_core.exceptions import AuthenticationError, PlatformError
from mcp_einvoicing_core.path_safety import reject_dot_segments

logger = logging.getLogger(__name__)

# httpx and httpcore emit full request headers (including Authorization/Cookie) at DEBUG
# level.  Suppress their debug output so credential material never appears in logs even
# when the root logger is configured at DEBUG.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# Warn if a proxy env var is set: all httpx clients use trust_env=False so the proxy
# would be silently ignored, which could produce confusing connectivity failures.
for _proxy_var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
    if os.environ.get(_proxy_var):
        logger.warning(
            "Environment variable %s is set but all e-invoicing HTTP clients use "
            "trust_env=False — the proxy will NOT be used.  Pass proxies= explicitly "
            "to BaseEInvoicingClient if proxy support is required.",
            _proxy_var,
        )
        break


# ---------------------------------------------------------------------------
# Certificate pinning (P2-14)
# ---------------------------------------------------------------------------


def _parse_cert_pins() -> dict[str, frozenset[str]]:
    """Parse EINVOICING_CERT_PINS env var into a hostname → fingerprint-set map.

    Format: ``host1:sha256hex,host2:sha256hex`` (multiple pins for the same host
    may appear as separate comma-separated entries).  Whitespace is ignored.

    Example::

        EINVOICING_CERT_PINS="api.ksef.mf.gov.pl:abc123def456...,agenciatributaria.gob.es:789abc..."

    Returns an empty dict when the env var is absent or empty (pinning disabled).
    """
    raw = os.environ.get("EINVOICING_CERT_PINS", "").strip()
    if not raw:
        return {}
    pins: dict[str, set[str]] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if ":" not in entry:
            continue
        host, _, fingerprint = entry.partition(":")
        host = host.strip().lower()
        fingerprint = fingerprint.strip().lower()
        if host and fingerprint:
            pins.setdefault(host, set()).add(fingerprint)
    return {h: frozenset(fps) for h, fps in pins.items()}


_CERT_PINS: dict[str, frozenset[str]] = _parse_cert_pins()


def _make_pin_hook(host: str, pins: frozenset[str]):
    """Return an httpx async response event hook that validates the peer cert fingerprint."""

    async def _check_pin(response: httpx.Response) -> None:
        ssl_obj = response.extensions.get("ssl_object")
        if ssl_obj is None:
            return
        try:
            cert_der: bytes | None = ssl_obj.getpeercert(binary_form=True)
        except Exception:
            return
        if cert_der is None:
            return
        fingerprint = hashlib.sha256(cert_der).hexdigest().lower()
        if fingerprint not in pins:
            raise PlatformError(
                status_code=0,
                message=(
                    f"Certificate pin mismatch for {host!r}. "
                    f"Got SHA-256={fingerprint[:16]}... — not in configured pin set. "
                    "Update EINVOICING_CERT_PINS or rotate the pinned fingerprint."
                ),
            )

    return _check_pin


# ---------------------------------------------------------------------------
# PKCS#12 / mTLS helpers
# ---------------------------------------------------------------------------


def _build_mtls_ssl_context(cert_path: str, cert_password: str | None) -> ssl.SSLContext:
    """Return an SSLContext loaded with the client certificate from a PKCS#12 file.

    The certificate and private key are extracted in memory using the
    ``cryptography`` library, written to a short-lived temporary file with
    restricted permissions, and immediately deleted after ``load_cert_chain``
    reads them.  The temp-file pattern is required because CPython's
    ``ssl.SSLContext.load_cert_chain`` only accepts file paths or PEM bytes
    (not in-memory key objects).

    Args:
        cert_path: Path to the PKCS#12 (.p12 / .pfx) file.
        cert_password: Passphrase for the file, or ``None`` if unprotected.

    Returns:
        An ``ssl.SSLContext`` configured for mutual TLS client authentication.

    Raises:
        ImportError: If ``cryptography`` is not installed.
        ValueError: If the PKCS#12 file has no certificate or private key.
        FileNotFoundError: If *cert_path* does not exist.
    """
    try:
        from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
        from cryptography.hazmat.primitives.serialization.pkcs12 import (  # noqa: PLC0415
            load_pkcs12,
        )
    except ImportError as exc:
        raise ImportError(
            "cryptography>=42.0.0 is required for MTLS. "
            "Install it: pip install 'cryptography>=42.0.0'"
        ) from exc

    raw = Path(cert_path).read_bytes()
    password = cert_password.encode() if cert_password else None
    p12 = load_pkcs12(raw, password)

    if p12.cert is None:
        raise ValueError(f"No certificate found in PKCS#12 file: {cert_path}")
    if p12.key is None:
        raise ValueError(f"No private key found in PKCS#12 file: {cert_path}")

    cert_pem = p12.cert.certificate.public_bytes(serialization.Encoding.PEM)
    key_pem = p12.key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )

    # create_default_context() leaves check_hostname=True and verify_mode=CERT_REQUIRED.
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    # Write cert+key to a mode-0700 temporary directory so the unencrypted PEM
    # is only visible to the current user, even on shared-runner /tmp.
    tmp_dir = tempfile.mkdtemp()
    os.chmod(tmp_dir, 0o700)
    tmp_path = os.path.join(tmp_dir, "client.pem")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(cert_pem + key_pem)
        os.chmod(tmp_path, 0o600)
        ctx.load_cert_chain(tmp_path)
    finally:
        Path(tmp_path).unlink(missing_ok=True)
        os.rmdir(tmp_dir)

    return ctx


# ---------------------------------------------------------------------------
# Shared transport hardening (CORE-3, v1.33.0)
# ---------------------------------------------------------------------------
#
# TLS context construction, certificate pinning, and trust_env=False were
# previously duplicated (or, in the AS4 client's case, simply missing) at
# every call site that needed a raw httpx.AsyncClient rather than the
# JSON/form/multipart-shaped BaseEInvoicingClient.request(). These two
# functions are the single place that policy is defined; both
# BaseEInvoicingClient._get_httpx_client() and AS4TransportClient.send()
# build their client through them.


def build_default_ssl_context() -> ssl.SSLContext:
    """Return a default-trust SSL context with this workspace's TLS 1.2 floor."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def build_hardened_async_client(
    target_url: str,
    *,
    timeout: float,
    ssl_context: ssl.SSLContext,
) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` with the workspace's standard hardening.

    Applies uniformly, regardless of caller:
    - ``trust_env=False``: HTTP_PROXY / HTTPS_PROXY env vars are ignored.
    - SHA-256 certificate pinning: if ``EINVOICING_CERT_PINS`` is set and
      *target_url*'s host is listed, a response hook verifies the peer
      cert fingerprint on every response.

    *ssl_context* is supplied by the caller (mTLS or default-trust with the
    TLS 1.2 floor already applied via ``build_default_ssl_context()``) so
    callers that need to cache and reuse an expensive-to-build mTLS context
    across requests (see ``BaseEInvoicingClient._get_httpx_client``) remain
    free to do so.
    """
    host = urlparse(target_url).hostname or ""
    event_hooks: dict[str, list] = {}
    if host and host.lower() in _CERT_PINS:
        event_hooks["response"] = [_make_pin_hook(host.lower(), _CERT_PINS[host.lower()])]

    return httpx.AsyncClient(
        timeout=timeout,
        verify=ssl_context,
        trust_env=False,
        event_hooks=event_hooks,
    )


# ---------------------------------------------------------------------------
# Auth mode enum
# ---------------------------------------------------------------------------


class AuthMode(StrEnum):
    """Authentication mode for BaseEInvoicingClient."""

    OAUTH2_CLIENT_CREDENTIALS = "oauth2_client_credentials"
    """Machine-to-machine OAuth2 (used by FR FlowClient and DirectoryClient)."""

    BEARER_TOKEN = "bearer_token"
    """Static or session Bearer token (e.g. KSeF Poland session tokens)."""

    NONE = "none"
    """No authentication — local processing or unauthenticated endpoints."""

    MTLS = "mtls"
    """Mutual TLS with client certificate (ES FACeB2B / AEAT, DE ELSTER, Peppol AS4).

    Pass ``cert_path`` and optionally ``cert_password`` to ``BaseEInvoicingClient``
    to activate. The PKCS#12 file is loaded once and reused for all requests.
    """

    API_KEY = "api_key"
    """Static API-key authentication, sent as a request header (v1.32.0).

    Pass an ``APIKeyConfig`` to ``BaseEInvoicingClient`` to activate. Covers a
    vendor that issues one opaque key expected verbatim (or with a fixed
    prefix like ``Bearer ``) in a named header, with no OAuth2/JWT flow — the
    dominant shape for Model C intermediaries (Mexican PACs, Indian GSPs). A vendor that
    instead expects the key as a URL query parameter, or needs a multi-step
    login exchange, is out of scope: subclass and override ``_get_headers()``
    for that shape.
    """

    JWS = "jws"
    """JWS-signed JWT bearer token (e.g. ES FACe integrator API).

    The client mints a short-lived JWT, signs it with RS256, and attaches the
    signing certificate's DER bytes (base64) as the JOSE header ``x5c`` claim,
    per FACe-manual-api-integradores.pdf s2.3. Pass a ``JWSConfig`` to
    ``BaseEInvoicingClient`` to activate. Private-key use is routed through
    the signer microservice (``SignerClient``) when configured; falls back to
    in-process signing only when the signer microservice is absent, mirroring
    the MTLS fallback pattern.
    """


# ---------------------------------------------------------------------------
# OAuth2 configuration (Pydantic-settings, env-var driven)
# ---------------------------------------------------------------------------


class OAuthValues(BaseModel):
    """Plain value object for OAuth2 credentials — no environment variable loading.

    Use this when constructing credentials programmatically (multi-country in-process
    deployments, secrets managers, test fixtures). BaseEInvoicingClient accepts
    OAuthValues directly so callers are not forced to bind to .env.

    For env-var / .env loading, use OAuthConfig (which extends this class).
    """

    token_url: str = Field(..., description="OAuth2 token endpoint URL")
    client_id: str = Field(..., description="OAuth2 Client ID")
    client_secret: str = Field(..., description="OAuth2 Client Secret")
    scope: str | None = Field(default=None, description="OAuth2 scope (optional)")
    http_timeout: float = Field(default=30.0, description="HTTP request timeout in seconds")

    @field_validator("token_url")
    @classmethod
    def strip_slash(cls, v: str) -> str:
        return v.rstrip("/")


class OAuthConfig(OAuthValues, BaseSettings):
    """OAuth2 client_credentials configuration loaded from environment variables.

    Country adapters subclass this to add platform-specific base URLs.
    FR: PAConfig(OAuthConfig) adds pa_base_url_flow and pa_base_url_directory.

    Inherits all fields from OAuthValues. The BaseSettings layer reads them from
    environment variables or a .env file. Pass an OAuthValues instance instead
    when you want to supply credentials without touching the process environment.
    """

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


class JWSConfig(BaseModel):
    """Configuration for ``AuthMode.JWS``: JWS-signed JWT bearer authentication.

    Mints a JWT on each token refresh, signs it with RS256 using the private
    key from a PKCS#12 file, and attaches the certificate's DER bytes
    (base64) as the JOSE header ``x5c`` claim (RFC 7515 s4.1.6). Country
    packages supply the platform-specific claim/header content (e.g. ES
    FACe's ``username`` claim, a SHA-1 digest of the certificate) via
    ``extra_claims`` / ``extra_header``: this class only carries the
    generic minting mechanics.
    """

    cert_path: str = Field(
        ..., description="Path to the PKCS#12 (.p12/.pfx) signing certificate + key."
    )
    cert_password: str | None = Field(
        default=None, description="Passphrase for the PKCS#12 file, or None if unprotected."
    )
    ttl_seconds: int = Field(
        default=300, description="Token validity window in seconds before it must be re-minted."
    )
    algorithm: str = Field(default="RS256", description="JWS signing algorithm.")
    extra_claims: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional JWT payload claims merged in alongside iat/exp.",
    )
    extra_header: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional JOSE header fields merged in alongside typ/alg/x5c.",
    )


class APIKeyConfig(BaseModel):
    """Configuration for ``AuthMode.API_KEY``: a static key sent in a request header.

    Covers the dominant auth shape for the Model C intermediaries this workspace
    has seen so far (Mexican PACs, Indian GSPs) — the vendor issues
    one opaque key or token and expects it verbatim (or with a fixed prefix) in
    a header, with no OAuth2/JWT flow. A vendor that instead expects the key as
    a URL query parameter, or that needs a multi-step login exchange, is out of
    scope here: subclass ``BaseEInvoicingClient`` and override ``_get_headers()``
    for that shape, same as before this class existed.
    """

    key: str = Field(..., description="The API key or token value.")
    header_name: str = Field(
        default="X-API-Key",
        description="Header name the key is sent under.",
    )
    value_prefix: str = Field(
        default="",
        description=(
            "Optional prefix before the key value, e.g. 'Bearer ' or 'ApiKey '. "
            "Empty by default — the raw key is sent verbatim."
        ),
    )


def _sign_jws_token(
    cert_info: Any,
    algorithm: str,
    extra_header: dict[str, Any],
    claims: dict[str, Any],
) -> str:
    """Sign *claims* as a compact JWS/JWT using *cert_info*'s private key.

    Shared by ``BaseEInvoicingClient``'s in-process JWS fallback and
    ``signer_service._SignerService._do_sign_jws`` (which holds the same
    ``_CertInfo`` shape from ``digital_signature._load_pkcs12``) so the
    x5c/signing logic is not duplicated between the two call sites.
    """
    from joserfc import jwt as _jose_jwt  # noqa: PLC0415
    from joserfc.jwk import RSAKey  # noqa: PLC0415

    x5c = [base64.b64encode(cert_info.cert_der).decode("ascii")]
    header: dict[str, Any] = {"typ": "JWT", "alg": algorithm, "x5c": x5c, **extra_header}
    key = RSAKey.import_key(cert_info.private_key)
    return _jose_jwt.encode(header, claims, key, algorithms=[algorithm])


class BaseEInvoicingConfig(BaseSettings):
    """Minimal env-var config shared by all country packages.

    Countries that need no HTTP (IT) inherit this with LOG_LEVEL only.
    Countries that need OAuth2 also inherit OAuthConfig.

    [DECISION: IT currently reads LOG_LEVEL and FATTURA_XSD_PATH directly via os.getenv().
     In the refactored IT adapter these become fields on ItalyConfig(BaseEInvoicingConfig).]
    """

    log_level: str = Field(default="INFO", description="Logging level (DEBUG/INFO/WARNING/ERROR)")
    debug: bool = Field(default=False, description="Enable debug logging (overrides log_level)")

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


# ---------------------------------------------------------------------------
# Token cache (extracted verbatim from FR config.py TokenCache)
# ---------------------------------------------------------------------------


class TokenCache:
    """OAuth2 Bearer token cache with expiry and idle-timeout management.

    The token is renewed EXPIRY_MARGIN_SECONDS before actual expiry to avoid
    401 rejections during in-flight requests.  Additionally, a token that has
    not been used for IDLE_TIMEOUT_SECONDS is evicted even if it has not yet
    expired — this limits the window during which a dormant token could be
    abused after a process compromise.

    Extracted verbatim from mcp-facture-electronique-fr config.py, then
    extended with idle-timeout (P2-23).
    """

    EXPIRY_MARGIN_SECONDS: int = 30
    IDLE_TIMEOUT_SECONDS: int = int(
        os.environ.get("EINVOICING_TOKEN_IDLE_TIMEOUT", "1800")
    )  # default 30 minutes

    def __init__(self) -> None:
        self._access_token: str | None = None
        self._expires_at: float = 0.0
        self._last_used_at: float = 0.0

    def is_valid(self) -> bool:
        """True if the cached token is still valid (with expiry and idle margins)."""
        if self._access_token is None:
            return False
        now = time.monotonic()
        if now >= self._expires_at - self.EXPIRY_MARGIN_SECONDS:
            return False
        if self._last_used_at > 0 and now - self._last_used_at > self.IDLE_TIMEOUT_SECONDS:
            return False
        return True

    def _set(self, access_token: str, expires_in: int) -> None:
        """Store a new token.  Called only by _fetch_oauth_token (the fetcher)."""
        self._access_token = access_token
        self._expires_at = time.monotonic() + expires_in
        self._last_used_at = time.monotonic()
        logger.debug("OAuth2 token renewed, expires in %ds", expires_in)

    # Public alias retained for backward compatibility; restricting callers to
    # the fetcher is enforced by convention (the fetcher is the only site that
    # calls this, and no tool handler has direct access to a TokenCache instance).
    set = _set

    def get(self) -> str | None:
        """Return the current valid token, or None if expired/idle/absent."""
        if not self.is_valid():
            return None
        self._last_used_at = time.monotonic()
        return self._access_token

    def invalidate(self) -> None:
        """Force renewal on the next call (call after receiving a 401)."""
        self._access_token = None
        self._expires_at = 0.0
        self._last_used_at = 0.0


# ---------------------------------------------------------------------------
# HTTP error messages (merged from FR flow_client.py + directory_client.py)
# ---------------------------------------------------------------------------

_HTTP_ERROR_MESSAGES: dict[int, str] = {
    400: "Bad request — check the request format or parameters",
    401: "Unauthenticated — invalid or expired token",
    403: "Access denied — insufficient rights on this resource",
    404: "Resource not found — the provided identifier does not exist",
    413: "Request body too large",
    422: "Unprocessable entity — the request data is semantically invalid",
    429: "Too many requests — rate limit exceeded, retry later",
    500: "Internal platform error — contact the service provider",
    503: "Service unavailable — the platform is under maintenance",
}


#: Default retry budget for 429/503 responses. Shared by BaseEInvoicingClient
#: (via _retry_delay/_request) and signer_service.py's _do_mtls_submit, so the
#: signer microservice's out-of-process mTLS path gets the same resilience as
#: the in-process direct-mTLS fallback path.
DEFAULT_MAX_RETRIES = 3


def compute_retry_delay(response: httpx.Response, attempt: int) -> float:
    """Compute seconds to wait before the next retry attempt.

    Parses the ``Retry-After`` header when present (both integer-seconds and
    HTTP-date forms). Falls back to exponential backoff: 1s, 2s, 4s … capped
    at 60s.

    Module-level (not a BaseEInvoicingClient method) so signer_service.py can
    reuse it without depending on an HTTP client instance.
    """
    header = response.headers.get("Retry-After", "").strip()
    if header:
        try:
            return max(0.0, float(header))
        except ValueError:
            pass
        try:
            from datetime import datetime  # noqa: PLC0415

            dt = parsedate_to_datetime(header)
            return max(0.0, (dt - datetime.now(UTC)).total_seconds())
        except Exception:
            pass
    return min(1.0 * (2**attempt), 60.0)


def _extract_platform_error(
    response: httpx.Response,
    detail: str = "",
    error_code: str | None = None,
) -> PlatformError:
    """Build a PlatformError from a failed HTTP response and pre-parsed detail.

    Body parsing is handled by BaseEInvoicingClient._parse_error_body() so that
    platform-specific schemas (XP Z12-013, KSeF, GSTN, SEFAZ …) can be handled
    by subclass overrides rather than growing this shared function.
    """
    code = response.status_code
    base_msg = _HTTP_ERROR_MESSAGES.get(code, f"HTTP error {code}")
    message = base_msg + (f" — {detail}" if detail else "")
    logger.error("HTTP %d from platform: %s", code, message)
    return PlatformError(
        status_code=code,
        message=message,
        error_code=error_code,
        response_body=response.content,
    )


# ---------------------------------------------------------------------------
# Base async HTTP client
# ---------------------------------------------------------------------------


class BaseEInvoicingClient:
    """Async HTTP client for national e-invoicing platforms.

    Extracted and generalised from FR FlowClient + DirectoryClient.
    Both FR clients share identical _request + 401-retry logic — that is the
    pattern captured here.

    Usage in country adapters:
      class FlowClient(BaseEInvoicingClient):
          def __init__(self, config: PAConfig, oauth: OAuthClient) -> None:
              super().__init__(
                  base_url=config.pa_base_url_flow,
                  auth_mode=AuthMode.OAUTH2_CLIENT_CREDENTIALS,
                  oauth_config=config,
                  http_timeout=config.http_timeout,
              )
    """

    def __init__(
        self,
        base_url: str,
        auth_mode: AuthMode = AuthMode.NONE,
        oauth_config: OAuthValues | None = None,
        token_cache: TokenCache | None = None,
        static_bearer_token: str | None = None,
        http_timeout: float = 30.0,
        cert_path: str | None = None,
        cert_password: str | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        jws_config: JWSConfig | None = None,
        api_key_config: APIKeyConfig | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._auth_mode = auth_mode
        self._oauth_config = oauth_config
        self._token_cache = token_cache if token_cache is not None else TokenCache()
        self._static_token = static_bearer_token
        self._http_timeout = http_timeout
        self._cert_path = cert_path
        self._cert_password = cert_password
        self._max_retries = max_retries
        self._jws_config = jws_config
        self._api_key_config = api_key_config
        self._mtls_ssl_context: ssl.SSLContext | None = None
        self._client: httpx.AsyncClient | None = None  # long-lived; built on first use

        if auth_mode == AuthMode.OAUTH2_CLIENT_CREDENTIALS and oauth_config is None:
            raise ValueError("oauth_config is required for OAUTH2_CLIENT_CREDENTIALS auth mode")
        if auth_mode == AuthMode.MTLS and cert_path is None:
            raise ValueError("cert_path is required for MTLS auth mode")
        if auth_mode == AuthMode.JWS and jws_config is None:
            raise ValueError("jws_config is required for JWS auth mode")
        if auth_mode == AuthMode.API_KEY and api_key_config is None:
            raise ValueError("api_key_config is required for API_KEY auth mode")

    def _get_httpx_client(self) -> httpx.AsyncClient:
        """Build and return a new ``httpx.AsyncClient`` for the active auth mode.

        Called once by ``_get_client()`` to initialise the long-lived client.
        The SSL context for MTLS is built here and cached on the instance;
        the client itself is built via ``build_hardened_async_client()`` so
        this class shares TLS/pinning/trust_env policy with every other
        caller (see the CORE-3 note above ``build_hardened_async_client``).

        Override in a subclass to inject a custom transport (e.g. ``respx``
        mock), a non-default trust store, or per-environment cert rotation.
        The returned client is kept alive for the lifetime of this instance —
        do not close it inside this method.
        """
        if self._auth_mode == AuthMode.MTLS:
            if self._mtls_ssl_context is None:
                assert self._cert_path is not None
                self._mtls_ssl_context = _build_mtls_ssl_context(
                    self._cert_path, self._cert_password
                )
            ssl_ctx = self._mtls_ssl_context
        else:
            ssl_ctx = build_default_ssl_context()

        return build_hardened_async_client(
            self._base_url, timeout=self._http_timeout, ssl_context=ssl_ctx
        )

    async def _get_client(self) -> httpx.AsyncClient:
        """Return the long-lived ``AsyncClient``, building it on first call.

        Rebuilds automatically if the client has been closed (e.g. after
        ``aclose()`` followed by reuse).
        """
        if self._client is None or self._client.is_closed:
            self._client = self._get_httpx_client()
        return self._client

    async def aclose(self) -> None:
        """Close the underlying ``AsyncClient`` and release all connections.

        Call this when the client instance will no longer be used.
        After calling ``aclose()``, the next ``_request()`` call will rebuild
        the client automatically, so the instance may be reused if needed.
        """
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def __aenter__(self) -> BaseEInvoicingClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def _fetch_oauth_token(self) -> str:
        """Obtain a new token via client_credentials grant.

        Extracted from FR OAuthClient._fetch_token().
        """
        assert self._oauth_config is not None

        data: dict[str, str] = {
            "grant_type": "client_credentials",
            "client_id": self._oauth_config.client_id,
            "client_secret": self._oauth_config.client_secret,
        }
        if self._oauth_config.scope:
            data["scope"] = self._oauth_config.scope

        try:
            async with httpx.AsyncClient(
                timeout=self._oauth_config.http_timeout, trust_env=False
            ) as client:
                response = await client.post(self._oauth_config.token_url, data=data)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Response body is redacted — it may echo client_secret in IdP error pages.
            logger.error(
                "OAuth2 token retrieval failed (status=%s, body redacted for security)",
                exc.response.status_code,
            )
            raise AuthenticationError(
                f"OAuth2 token retrieval failed: {exc.response.status_code}"
            ) from exc

        payload = response.json()
        access_token = payload.get("access_token")
        if not access_token:
            raise AuthenticationError(
                f"Invalid OAuth2 token response — access_token missing: {payload}"
            )

        expires_in = int(payload.get("expires_in", 3600))
        self._token_cache.set(access_token, expires_in)
        return access_token

    async def _mint_jws_token(self) -> tuple[str, int]:
        """Mint a fresh JWS-signed JWT per ``self._jws_config``.

        Routes private-key use through the signer microservice
        (``SignerClient``) when configured, so the private key never enters
        this process. Falls back to in-process signing (via
        ``digital_signature._load_pkcs12`` + ``_sign_jws_token``) only when
        the signer microservice is not configured, mirroring the MTLS
        fallback pattern used elsewhere in this codebase.

        Returns:
            (compact JWT string, TTL in seconds) for the caller to cache.
        """
        assert self._jws_config is not None
        config = self._jws_config
        now = int(time.time())
        claims: dict[str, Any] = {
            "iat": now,
            "exp": now + config.ttl_seconds,
            **config.extra_claims,
        }

        from mcp_einvoicing_core.signer_client import SignerClient  # noqa: PLC0415

        if SignerClient.is_configured():
            client = SignerClient.from_env()
            token = await client.sign_jws(
                claims, algorithm=config.algorithm, extra_header=config.extra_header
            )
            return token, config.ttl_seconds

        from mcp_einvoicing_core.digital_signature import _load_pkcs12  # noqa: PLC0415

        cert_info = _load_pkcs12(config.cert_path, config.cert_password)
        token = _sign_jws_token(cert_info, config.algorithm, config.extra_header, claims)
        return token, config.ttl_seconds

    async def _get_bearer_token(self) -> str:
        """Return a valid Bearer token (cached, freshly fetched, or freshly minted)."""
        if self._auth_mode == AuthMode.OAUTH2_CLIENT_CREDENTIALS:
            cached = self._token_cache.get()
            if cached:
                return cached
            return await self._fetch_oauth_token()

        if self._auth_mode == AuthMode.BEARER_TOKEN:
            if not self._static_token:
                raise AuthenticationError("static_bearer_token is not set")
            return self._static_token

        if self._auth_mode == AuthMode.JWS:
            cached = self._token_cache.get()
            if cached:
                return cached
            token, ttl = await self._mint_jws_token()
            self._token_cache.set(token, ttl)
            return token

        raise AuthenticationError(f"Auth mode {self._auth_mode} does not use Bearer tokens")

    async def _get_headers(self) -> dict[str, str]:
        """Build request headers according to auth mode."""
        headers: dict[str, str] = {"Accept": "application/json"}

        if self._auth_mode in (
            AuthMode.OAUTH2_CLIENT_CREDENTIALS,
            AuthMode.BEARER_TOKEN,
            AuthMode.JWS,
        ):
            token = await self._get_bearer_token()
            headers["Authorization"] = f"Bearer {token}"

        elif self._auth_mode == AuthMode.MTLS:
            # The client certificate (loaded in _get_httpx_client) is the
            # authentication mechanism; no Authorization header is needed.
            pass

        elif self._auth_mode == AuthMode.API_KEY:
            assert self._api_key_config is not None
            headers[self._api_key_config.header_name] = (
                f"{self._api_key_config.value_prefix}{self._api_key_config.key}"
            )

        return headers

    def _parse_error_body(self, response: httpx.Response) -> tuple[str, str | None]:
        """Extract (detail, error_code) from a failed response body.

        Override in a subclass to handle platform-specific error schemas:

            class FRFlowClient(BaseEInvoicingClient):
                def _parse_error_body(self, response):
                    try:
                        body = response.json()
                        # XP Z12-013 error schema
                        return body.get("errorMessage") or "", body.get("errorCode")
                    except Exception:
                        return super()._parse_error_body(response)

        The base implementation handles generic REST schemas:
        {detail}, {message}, {error_description}, {error}.
        """
        try:
            body = response.json()
            detail: str = (
                body.get("detail")
                or body.get("message")
                or body.get("error_description")
                or body.get("error")
                or ""
            )
            return detail, None
        except Exception:
            return (response.text[:300] if response.text else ""), None

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        """Compute seconds to wait before the next retry attempt.

        Parses the ``Retry-After`` header when present (both integer-seconds
        and HTTP-date forms). Falls back to exponential backoff: 1s, 2s, 4s
        … capped at 60s.
        """
        return compute_retry_delay(response, attempt)

    def invalidate_token(self) -> None:
        """Invalidate the cached token. Call after receiving a 401.

        A static bearer token is configuration, not a cached value: it is kept.
        """
        self._token_cache.invalidate()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        retry_on_401: bool = True,
    ) -> httpx.Response:
        """Public HTTP request. Country packages should call this instead of `_request`.

        ``headers`` adds request-specific headers (for example a pagination token). It
        never replaces a header the client sets itself, such as ``Authorization``.

        ``content`` sends a raw body (for example an XML document). Name its media type
        with a ``Content-Type`` entry in ``headers``. It cannot be combined with
        ``json``, ``data`` or ``files``.
        """
        return await self._request(
            method,
            path,
            params=params,
            json=json,
            data=data,
            files=files,
            content=content,
            headers=headers,
            retry_on_401=retry_on_401,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        retry_on_401: bool = True,
    ) -> httpx.Response:
        """Execute an HTTP request with automatic 401 retry and backoff for 429/503.

        - 401: invalidates the token cache and retries exactly once. With a static
          bearer token there is no retry: the 401 is raised with its body.
        - 429 / 503: retries up to self._max_retries times, sleeping according
          to _retry_delay() (Retry-After header or exponential backoff).
        - Error body parsing is delegated to _parse_error_body(), which
          subclasses can override for platform-specific error schemas.
        - A path with a "." or ".." segment raises UnsafePathError before any
          token or network call.
        """
        if content is not None and (json is not None or data is not None or files is not None):
            raise ValueError("content cannot be combined with json, data or files")
        reject_dot_segments(path)
        url = f"{self._base_url}{path}"
        client = await self._get_client()

        for attempt in range(self._max_retries + 1):
            request_headers = await self._get_headers()
            # Content-Type is set automatically by httpx for json/multipart
            if json is not None and files is None:
                request_headers["Content-Type"] = "application/json"
            if headers:
                reserved = {name.lower() for name in request_headers}
                request_headers.update(
                    {k: v for k, v in headers.items() if k.lower() not in reserved}
                )

            response = await client.request(
                method,
                url,
                headers=request_headers,
                params=params,
                json=json,
                data=data,
                files=files,
                content=content,
            )

            # A static token cannot be renewed: report the server's answer.
            if (
                response.status_code == 401
                and retry_on_401
                and self._auth_mode != AuthMode.BEARER_TOKEN
            ):
                logger.info("Token rejected (401), invalidating and retrying once")
                self.invalidate_token()
                return await self._request(
                    method,
                    path,
                    params=params,
                    json=json,
                    data=data,
                    files=files,
                    content=content,
                    headers=headers,
                    retry_on_401=False,
                )

            if response.status_code in (429, 503) and attempt < self._max_retries:
                delay = self._retry_delay(response, attempt)
                logger.warning(
                    "HTTP %d — retrying in %.1fs (attempt %d/%d)",
                    response.status_code,
                    delay,
                    attempt + 1,
                    self._max_retries,
                )
                await asyncio.sleep(delay)
                continue

            if not response.is_success:
                detail, error_code = self._parse_error_body(response)
                raise _extract_platform_error(response, detail, error_code)

            return response

        # Unreachable: the loop always returns or raises, but satisfies type checkers.
        detail, error_code = self._parse_error_body(response)  # type: ignore[possibly-undefined]
        raise _extract_platform_error(response, detail, error_code)  # type: ignore[possibly-undefined]
