"""Zammad MCP Server configuration — a bg-mcpcore ``BaseMcpSettings`` subclass.

The cross-cutting settings (environment, transport, MCP identity, auth
persistence, OIDC, rate limiting, observability, AND the role allowlist / audit
toggle — ``MCP_ALLOWED_ROLES`` / ``MCP_ROLE_CHECK_AUDIT_ONLY``) all come from
``bg_mcpcore.BaseMcpSettings``. This subclass adds only the Zammad-specific
backend + OAuth2 fields, narrows ``auth_mode`` to the Zammad-supported set,
overrides the role-allowlist default to Zammad's safer "Agents + Admins only",
and enforces the per-mode credential requirements (the universal fail-closed
invariants — none-in-prod, JWT key, Fernet storage key — run in core first).

Two trust boundaries:
- inbound (AI client -> MCP)   - OAuth 2.1 + PKCE via Zammad / external OIDC
- outbound (MCP -> Zammad API) - per-user Bearer (zammad mode) or a static Token
                                 (oidc / none) — declared in the profile via the
                                 ``per_user_token`` resolver, no longer code here.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated

from bg_mcpcore import BaseMcpSettings
from bg_mcpcore.settings import get_settings as _core_get_settings
from bg_mcpcore.settings.enums import Environment as Environment  # re-exported for callers
from bg_mcpcore.settings.helpers import split_csv
from pydantic import Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import NoDecode

# The only scope Zammad's Doorkeeper accepts (`default_scopes :full`, no
# optional scopes, no scope field on the OAuth application form).
ZAMMAD_OAUTH_SCOPE = "full"


class AuthMode(StrEnum):
    # Primary mode: Zammad itself is the OAuth2 provider; the user's upstream
    # token is forwarded to every Zammad API call so Zammad's own role system
    # enforces fine-grained access in the caller's context.
    ZAMMAD = "zammad"
    # Secondary mode: an external OIDC IdP authenticates; Zammad calls use a
    # static ZAMMAD_API_TOKEN.
    OIDC = "oidc"
    # Development only: no auth on the MCP endpoint (requires a ZAMMAD_API_TOKEN).
    NONE = "none"


class ZammadRole(StrEnum):
    ADMIN = "admin"
    AGENT = "agent"
    CUSTOMER = "customer"


# What somebody types who expects a switch instead of a list.
_NOT_AN_EXTENSION = frozenset(
    {"none", "true", "false", "yes", "no", "on", "off", "null", "default", "0", "1"}
)


def _has_value(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, SecretStr):
        return bool(value.get_secret_value().strip())
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


class Settings(BaseMcpSettings):
    """Zammad-specific settings on top of the shared bg-mcpcore base."""

    # Narrow the generic ``auth_mode`` (a free str on the base) to Zammad's set.
    auth_mode: AuthMode = AuthMode.NONE

    # This server's consent-screen name (the base leaves it required).
    mcp_display_name: str = "BAUER GROUP Zammad"

    # Override the base's empty default: Zammad gates to Agents + Admins by
    # default. The profile's ``access_control`` block activates the gate; CSV
    # parsing of MCP_ALLOWED_ROLES + the audit toggle are inherited from the base.
    mcp_allowed_roles: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["Admin", "Agent"],
        description="Zammad role names allowed to use this MCP (case-insensitive).",
    )

    # ── Zammad backend ───────────────────────────────────────────────────────
    zammad_url: HttpUrl = Field(
        default="http://zammad:3000",  # type: ignore[assignment]
        description="Base URL of the Zammad instance (without /api/v1).",
    )
    zammad_api_token: SecretStr | None = Field(
        default=None,
        description="Static Zammad Personal Access Token used in oidc / none modes.",
    )
    zammad_http_timeout: int = Field(default=30, ge=1, le=300)
    zammad_verify_tls: bool = True

    # ── Attachment limits ────────────────────────────────────────────────────
    # Two axes, deliberately separate, because they bound different costs.
    #
    # TRANSFER is about bytes on the wire, and is ONE limit for both directions:
    # a separate read and write limit could only ever disagree, and the state
    # they disagreed into - upload 10 MiB, refuse to read it back at 5 MiB - is
    # the one nobody wants.
    #
    # RESPONSE is about what actually reaches the caller, and it is a different
    # quantity entirely. A 9 MB PDF may extract to 20 KB of text and is cheap to
    # return; a 4 MB log file passes any file-size guard and then costs roughly
    # a million tokens. Guarding the file size alone lets the expensive case
    # through and blocks the free one, which is exactly backwards.
    #
    # Every byte limit measures DECODED bytes. Base64 inflates by 4/3, so a
    # limit on the encoded string would silently pass three quarters of its
    # nominal value and be inexplicable to the caller. Zammad's own request-body
    # limit applies to the inflated size, so the article limit keeps headroom
    # (25 MiB of payload is roughly 33 MiB of body).
    zammad_attachment_max_transfer_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=1,
        le=100 * 1024 * 1024,
        description=(
            "Largest single attachment this server will move, in either "
            "direction. Reading refuses a bigger file before transferring it; "
            "uploading refuses one before sending it."
        ),
    )
    zammad_attachment_max_article_bytes: int = Field(
        default=25 * 1024 * 1024,
        ge=1,
        le=200 * 1024 * 1024,
        description="Max decoded size of all attachments in one article.",
    )
    zammad_attachment_max_text_bytes: int = Field(
        default=256 * 1024,
        ge=1024,
        le=8 * 1024 * 1024,
        description=(
            "Largest text or extracted-text body returned to the caller. "
            "Anything longer is truncated and flagged, never silently cut."
        ),
    )
    zammad_attachment_max_blob_bytes: int = Field(
        default=2 * 1024 * 1024,
        ge=1024,
        le=32 * 1024 * 1024,
        description=(
            "Largest file returned as raw bytes. Above this the caller gets "
            "metadata and a reason instead - a base64 blob nothing can read is "
            "expensive and useless."
        ),
    )
    zammad_attachment_upload_enabled: bool = Field(
        default=True,
        description=(
            "Allow attaching files. When false the attachments parameter is "
            "removed from the tool schemas rather than rejected at call time."
        ),
    )

    zammad_attachment_blocked_extensions: Annotated[frozenset[str] | None, NoDecode] = Field(
        default=None,
        description=(
            "File extensions this server refuses to attach, comma-separated. A list "
            "replaces the built-in one, 'none' switches the check off, unset or "
            "empty keeps the built-in list (uploads.DENIED_EXTENSIONS)."
        ),
    )

    @field_validator("zammad_attachment_blocked_extensions", mode="before")
    @classmethod
    def _parse_extensions(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        entries = [entry.lower() for entry in split_csv(value)]
        if not entries:
            # Compose passes an unset variable through as "". Reading that as
            # "block nothing" would drop the check without anybody asking for it.
            return None
        if entries == ["none"]:
            return frozenset()
        names = [entry.removeprefix("*").removeprefix(".") for entry in entries]
        # "exe;msi", "exe.msi" or "true" would each be one extension that no file
        # has. It would replace the built-in list, and the check would be off.
        invalid = [n for n in names if n in _NOT_AN_EXTENSION or not re.fullmatch(r"\w[\w-]*", n)]
        if invalid:
            raise ValueError(
                "ZAMMAD_ATTACHMENT_BLOCKED_EXTENSIONS takes extensions separated by commas "
                "(exe,msi,js), the single word none to block nothing, or no value for the "
                f"built-in list. Not understood: {', '.join(map(repr, invalid))}."
            )
        return frozenset(f".{name}" for name in names)

    # ── File upload slots ────────────────────────────────────────────────────
    # Files that reach the server over HTTP instead of through the model. They
    # have limits of their own because they cost something else: an upload is
    # streamed from disk to Zammad and never held in memory, while the transfer
    # limit above bounds files this process has to hold whole.
    upload_enabled: bool = Field(
        default=True,
        description=(
            "Offer request_file_upload / get_file_upload and the /uploads routes. "
            "Has no effect when ZAMMAD_ATTACHMENT_UPLOAD_ENABLED is false."
        ),
    )
    upload_max_bytes: int = Field(
        default=50 * 1024 * 1024,
        ge=1,
        le=1024 * 1024 * 1024,
        description="Largest single uploaded file, in decoded bytes.",
    )
    upload_max_total_bytes_per_message: int = Field(
        default=50 * 1024 * 1024,
        ge=1,
        le=1024 * 1024 * 1024,
        description="Max decoded size of all uploads in one message.",
    )
    upload_ttl_seconds: int = Field(
        default=900, ge=30, le=86_400, description="Lifetime of an upload slot."
    )
    upload_max_pending_per_user: int = Field(
        default=20, ge=1, le=1000, description="Open upload slots per user."
    )
    upload_dir: str | None = Field(
        default=None,
        description="Where uploads wait. Unset = a directory below the system's temp dir.",
    )
    upload_public_base_url: HttpUrl | None = Field(
        default=None,
        description="Base of the upload addresses. Unset = PUBLIC_BASE_URL.",
    )

    @field_validator("upload_dir", "upload_public_base_url", mode="before")
    @classmethod
    def _empty_means_unset(cls, value: object) -> object:
        # Compose passes `${UPLOAD_DIR:-}` through as "". As a path that would
        # be the working directory.
        return None if isinstance(value, str) and not value.strip() else value

    # ── Zammad OAuth2 (AUTH_MODE=zammad) ──────────────────────────────────────
    zammad_oauth_client_id: str | None = None
    zammad_oauth_client_secret: SecretStr | None = None
    # Zammad's OAuth2 server is plain Doorkeeper configured with
    # `default_scopes :full` and `optional_scopes` commented out, and its OAuth
    # application form has no scope field at all — so `oauth_applications.scopes`
    # stays empty and Doorkeeper's ScopeChecker validates against
    # `server_scopes == ["full"]`. Requesting anything else (the intuitive
    # "read write", for instance) fails pre-authorization with `invalid_scope`
    # AFTER the user has already logged in. Zammad's own per-request scope check
    # is commented out, so `full` gives up nothing. See validate_provider_auth.
    zammad_oauth_scopes: str = "full"
    zammad_oauth_authorize_path: str = "/oauth/authorize"
    zammad_oauth_token_path: str = "/oauth/token"
    zammad_userinfo_path: str = Field(
        default="/api/v1/users/me",
        description="Endpoint used to validate the upstream token + read the role set.",
    )

    # ── Inbound verification performance ──────────────────────────────────────
    # Every MCP request (initialize, tools/list, every tools/call) re-validates
    # the caller's opaque Zammad token against /api/v1/users/me, because Zammad
    # issues no JWT that could be verified offline. A ten-tool Claude turn is
    # ten Rails round-trips. This caches a SUCCESSFUL verification for a few
    # seconds, keyed on a hash of the token.
    #
    # The trade-off is bounded staleness: a revoked token, a deactivated user or
    # a role change takes up to this many seconds to take effect. Failures are
    # never cached, so a rejection is always live. 0 disables caching entirely.
    mcp_role_cache_ttl_seconds: int = Field(
        default=30,
        ge=0,
        le=300,
        description=(
            "Seconds to cache a successful token verification (and with it the "
            "caller's role set). 0 = verify against Zammad on every request."
        ),
    )

    # ── Inbound DCR allowlist (off by default, on purpose) ───────────────────
    # MCP clients register dynamically (RFC 7591) precisely BECAUSE a server
    # cannot know its clients in advance — that is the point of the mechanism.
    # Enumerating vendor callback URLs here therefore works against the
    # protocol: it locks the server to whichever clients happened to be known
    # on the day it was configured, and a new agent is refused at registration
    # with an error nobody can act on from the client side. ChatGPT does not
    # even use DCR (it prefers Client ID Metadata Documents), so no list could
    # be complete.
    #
    # Default is therefore EMPTY = accept any client, matching FastMCP's own
    # default and the sibling servers in this fleet. The controls that actually
    # bound the damage are elsewhere and always on: the consent screen names the
    # client and its redirect target before anything is issued, MCP_ALLOWED_ROLES
    # decides who may use the server at all, and every call runs with that user's
    # own Zammad permissions and is written to the audit log.
    #
    # Set it when a deployment knows its client set and wants defence in depth —
    # the residual risk it removes is a phishing flow where a user is talked
    # into approving a consent screen for a client the attacker registered.
    # The MCP spec requires every redirect URI to be loopback or HTTPS, so a
    # sensible restrictive value looks like:
    #   https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback,http://localhost:*,http://127.0.0.1:*
    mcp_allowed_client_redirect_uris: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "CSV of redirect-URI patterns dynamically-registered clients may use "
            "(a trailing * is a wildcard). Empty (default) = accept any client, "
            "which is what keeps the server usable from any MCP-capable agent."
        ),
    )

    @field_validator("mcp_allowed_client_redirect_uris", mode="before")
    @classmethod
    def _parse_redirect_uris_csv(cls, value: object) -> list[str]:
        return split_csv(value)  # type: ignore[arg-type]

    # ── On-behalf-of guard ────────────────────────────────────────────────────
    # The profile's per_user_token resolver applies ZAMMAD_API_TOKEN whenever no
    # per-user token can be resolved — a warning, not an error. In zammad mode
    # that would silently downgrade "acts with the caller's rights" to
    # "acts as whoever owns the PAT" (typically an admin). We therefore refuse
    # the combination outright unless an operator opts in explicitly.
    mcp_allow_static_fallback: bool = Field(
        default=False,
        description=(
            "Permit ZAMMAD_API_TOKEN alongside AUTH_MODE=zammad. Off by default: "
            "the fallback defeats per-user on-behalf-of access."
        ),
    )

    # ── Validators ─────────────────────────────────────────────────────────────

    def validate_provider_auth(self) -> None:
        """Per-mode credential checks (core invariants already ran)."""
        # Attachment limits first: this combination fails every affected call at
        # runtime, which is a far worse place to discover it than boot.
        if self.zammad_attachment_max_article_bytes < self.zammad_attachment_max_transfer_bytes:
            raise ValueError(
                "ZAMMAD_ATTACHMENT_MAX_ARTICLE_BYTES must be >= "
                "ZAMMAD_ATTACHMENT_MAX_TRANSFER_BYTES, otherwise a single file "
                "at the per-file limit can never be attached."
            )
        if self.upload_max_total_bytes_per_message < self.upload_max_bytes:
            raise ValueError(
                "UPLOAD_MAX_TOTAL_BYTES_PER_MESSAGE must be >= UPLOAD_MAX_BYTES, "
                "otherwise a file at the per-file limit can be uploaded but never sent."
            )
        if self.auth_mode is AuthMode.NONE:
            if not _has_value(self.zammad_api_token):
                raise ValueError(
                    "ZAMMAD_API_TOKEN is required when AUTH_MODE=none "
                    "(no upstream user tokens are issued in this mode)"
                )
        elif self.auth_mode is AuthMode.ZAMMAD:
            missing = [
                name
                for name in ("zammad_oauth_client_id", "zammad_oauth_client_secret")
                if not _has_value(getattr(self, name))
            ]
            if missing:
                raise ValueError(
                    f"{', '.join(n.upper() for n in missing)} required for AUTH_MODE=zammad. "
                    "Create an OAuth2 application in Zammad: "
                    "Admin -> System -> API -> Applications -> New Application."
                )
            # Doorkeeper only knows `full` (see the field comment above). Catching
            # this at boot beats catching it as an `invalid_scope` redirect after
            # the user has already typed their password.
            requested = set(self.zammad_oauth_scopes.split())
            if requested != {ZAMMAD_OAUTH_SCOPE}:
                raise ValueError(
                    f"ZAMMAD_OAUTH_SCOPES must be exactly '{ZAMMAD_OAUTH_SCOPE}' for "
                    f"AUTH_MODE=zammad, got {sorted(requested) or ['(empty)']}. Zammad runs "
                    "Doorkeeper with `default_scopes :full` and no optional scopes, so any "
                    "other value is rejected with invalid_scope during authorization."
                )
            if _has_value(self.zammad_api_token) and not self.mcp_allow_static_fallback:
                raise ValueError(
                    "ZAMMAD_API_TOKEN must be empty when AUTH_MODE=zammad. The profile's "
                    "per_user_token resolver falls back to it whenever a per-user token is "
                    "missing, which would silently run tool calls as the token's owner "
                    "(usually an admin) instead of the calling user. Set "
                    "MCP_ALLOW_STATIC_FALLBACK=true only if you accept that."
                )
        elif self.auth_mode is AuthMode.OIDC:
            has_discovery = bool(self.oidc_discovery_url)
            has_explicit = all(
                _has_value(getattr(self, name))
                for name in ("oidc_auth_uri", "oidc_token_uri", "oidc_jwks_uri")
            )
            if not (has_discovery or has_explicit):
                raise ValueError(
                    "AUTH_MODE=oidc requires OIDC_DISCOVERY_URL "
                    "or all of OIDC_AUTH_URI / OIDC_TOKEN_URI / OIDC_JWKS_URI"
                )
            missing = [
                name
                for name in ("oidc_client_id", "oidc_client_secret")
                if not _has_value(getattr(self, name))
            ]
            if missing:
                raise ValueError(f"{', '.join(n.upper() for n in missing)} required for AUTH_MODE=oidc")
            if not _has_value(self.zammad_api_token):
                raise ValueError(
                    "ZAMMAD_API_TOKEN is required when AUTH_MODE=oidc "
                    "(external OIDC tokens cannot be used to call Zammad's API)"
                )

    # ── Convenience accessors ──────────────────────────────────────────────────

    @property
    def file_uploads_active(self) -> bool:
        """Whether upload slots can work here: allowed, and with a route to them."""
        return (
            self.upload_enabled
            and self.zammad_attachment_upload_enabled
            and self.mcp_transport != "stdio"
        )

    @property
    def zammad_api_base(self) -> str:
        return str(self.zammad_url).rstrip("/") + "/api/v1"

    @property
    def zammad_authorize_url(self) -> str:
        return str(self.zammad_url).rstrip("/") + self.zammad_oauth_authorize_path

    @property
    def zammad_token_url(self) -> str:
        return str(self.zammad_url).rstrip("/") + self.zammad_oauth_token_path

    @property
    def zammad_userinfo_url(self) -> str:
        return str(self.zammad_url).rstrip("/") + self.zammad_userinfo_path


def get_settings(force_reload: bool = False) -> Settings:
    """Lazy singleton (delegates to bg-mcpcore's per-class settings cache)."""
    return _core_get_settings(Settings, force_reload=force_reload)


__all__ = [
    "ZAMMAD_OAUTH_SCOPE",
    "AuthMode",
    "Environment",
    "Settings",
    "ZammadRole",
    "get_settings",
]
