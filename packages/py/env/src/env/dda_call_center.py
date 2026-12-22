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

from pydantic import Field, SecretStr, ValidationError

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret

# Signing and HMAC keys carry a minimum length: a short key is a rejected setting, not a weak one
# silently accepted.
_SIGNING_KEY_MIN_LENGTH = 32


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
