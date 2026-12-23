"""DDA call-center settings: the backend secrets the design binds as workspace secrets.

The design (spec section 5) names the backend credentials — Genesys, UAEPASS, ServiceNow, email,
SMS, the Mistral webhook HMAC key and the survey signing key — and binds them as workspace
secrets, so each field is marked :class:`WorkspaceSecret`. Every field is a :class:`SecretStr`:
reprs and str() mask the value.

``Settings.from_env()`` is the entry point later tasks use. A rejected setting never surfaces its
value: pydantic quotes the failing input in its own error text (a raw ``ValidationError`` would
print the secret), so ``from_env`` re-raises a :class:`SettingsError` that names only the invalid
fields, with the original error suppressed.
"""

from typing import Annotated, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret

# Signing and HMAC keys carry a minimum length: a short key is a rejected setting, not a weak one
# silently accepted.
_SIGNING_KEY_MIN_LENGTH = 32

_ABSOLUTE_URI_SCHEMES = frozenset({"http", "https"})


def require_absolute_uri(value: str) -> str:
    """Return `value` when it is an absolute http(s) URI with a host, else raise ValueError.

    The OIDC redirect URI and the UAEPASS endpoints must be absolute and registered: a relative
    default would let a deployment drift from the registered callback without anyone noticing, and
    the callback validation compares the redirect URI exactly.
    """
    parts = urlsplit(value)
    if parts.scheme not in _ABSOLUTE_URI_SCHEMES or not parts.netloc:
        raise ValueError("must be an absolute http(s) URI with a host")
    return value


class SettingsError(ValueError):
    """The settings are invalid. The message names the fields, never their values."""


class Settings(BaseEnv):
    genesys_client_secret: Annotated[SecretStr | None, WorkspaceSecret()] = None
    uaepass_client_secret: Annotated[SecretStr | None, WorkspaceSecret()] = None
    servicenow_password: Annotated[SecretStr | None, WorkspaceSecret()] = None
    email_api_key: Annotated[SecretStr | None, WorkspaceSecret()] = None
    sms_api_key: Annotated[SecretStr | None, WorkspaceSecret()] = None
    mistral_webhook_secret: Annotated[
        SecretStr | None, WorkspaceSecret(), Field(min_length=_SIGNING_KEY_MIN_LENGTH)
    ] = None
    survey_signing_key: Annotated[
        SecretStr | None, WorkspaceSecret(), Field(min_length=_SIGNING_KEY_MIN_LENGTH)
    ] = None
    # The UAEPASS OIDC client and its endpoints. The redirect URI must be the absolute registered
    # callback URL: relative values are rejected here, and an unset value blocks the auth flow
    # rather than falling back to a relative default.
    oidc_redirect_uri: str | None = None
    uaepass_client_id: str | None = None
    uaepass_authorization_endpoint: str | None = None
    uaepass_token_endpoint: str | None = None
    uaepass_issuer: str | None = None
    uaepass_jwks_endpoint: str | None = None
    # The ServiceNow instance and its configurable table/field mapping (plan task 7). The instance
    # URL must be absolute; the table and sentiment field stay unset unless the non-production
    # instance declares them, so no production value is assumed. The password above is the secret.
    servicenow_instance_url: str | None = None
    servicenow_username: str | None = None
    servicenow_table: str | None = None
    servicenow_sentiment_field: str | None = None
    # The absolute production base URL the signed survey links are built from (plan task 10).
    # Unset or relative values fail notification wiring closed rather than emitting a broken link.
    survey_base_url: str | None = None
    # The synthetic operator demo console (plan task 3). Sign-in is refused until the demo is
    # explicitly enabled, and the only accepted identity is `synthetic-operator` with role
    # `operator`; this flag never enables anything else.
    operator_demo_enabled: bool = False
    # The operator session lifetime in seconds. Bounded so a demo session can neither linger
    # past a shift nor be minted with a near-zero TTL by a typo.
    operator_session_ttl_seconds: int = Field(default=3600, ge=60, le=28800)

    @field_validator(
        "oidc_redirect_uri",
        "uaepass_authorization_endpoint",
        "uaepass_token_endpoint",
        "uaepass_issuer",
        "uaepass_jwks_endpoint",
        "servicenow_instance_url",
        "survey_base_url",
    )
    @classmethod
    def _absolute_uris(cls, value: str | None) -> str | None:
        return None if value is None else require_absolute_uri(value)

    @classmethod
    def from_env(cls) -> Self:
        """Build from the environment and the root `.env`, failing value-free.

        Raises :class:`SettingsError` naming only the invalid fields when validation fails; the
        pydantic error that quotes the rejected input is suppressed, so neither the message nor
        the formatted traceback carries a secret value.
        """
        try:
            return cls()
        except ValidationError as error:
            fields = sorted({".".join(str(part) for part in entry["loc"]) for entry in error.errors()})
            raise SettingsError(f"invalid settings: {', '.join(fields)}") from None
