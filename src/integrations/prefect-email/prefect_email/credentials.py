"""Credential classes used to perform authenticated interactions with email services"""

import ssl
import time
from collections.abc import Callable
from enum import Enum
from functools import partial
from smtplib import SMTP, SMTP_SSL
from typing import Optional, Union

import httpx
from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator

from prefect.blocks.core import Block
from prefect.client.orchestration import get_client
from prefect.client.schemas.actions import BlockDocumentUpdate
from prefect.logging.loggers import get_logger, get_run_logger
from prefect.utilities.asyncutils import run_coro_as_sync

internal_logger = get_logger(__name__)


class SMTPType(Enum):
    """
    Protocols used to secure email transmissions.
    """

    SSL = 465
    STARTTLS = 587
    INSECURE = 25


class SMTPServer(Enum):
    """
    Server used to send email.
    """

    AOL = "smtp.aol.com"
    ATT = "smtp.mail.att.net"
    COMCAST = "smtp.comcast.net"
    ICLOUD = "smtp.mail.me.com"
    GMAIL = "smtp.gmail.com"
    OFFICE365 = "smtp.office365.com"
    OUTLOOK = "smtp-mail.outlook.com"
    YAHOO = "smtp.mail.yahoo.com"


def _cast_to_enum(obj: Union[str, SMTPType], enum: Enum, restrict: bool = False):
    """
    Casts string to an enum member, if valid; else returns the input
    obj, or raises a ValueError if restrict.

    Args:
        obj: A member's name of the enum.
        enum: An Enum class.
        restrict: Whether to only allow passing members from the enum.

    Returns:
        A member of the enum.
    """
    if isinstance(obj, enum):
        # if already an enum member, continue
        return obj
    valid_enums = list(enum.__members__)

    # capitalize and try to match an enum member
    if obj.upper() not in valid_enums:
        if restrict:
            raise ValueError(f"Must be one of {valid_enums}; got {obj!r}")
        else:
            # primarily used for SMTPServer so that users
            # can pass in their custom servers not listed
            # as one of the SMTPServer Enum values.
            return obj
    else:
        return getattr(enum, obj.upper())


def _xoauth2_auth_object(username: str, access_token: str) -> Callable[..., str]:
    """
    Builds the authobject that `smtplib.SMTP.auth` uses for the XOAUTH2 mechanism.

    The initial response carries the bearer token. If the server rejects it, it
    sends a challenge with error details; an empty reply is the documented way
    to finish the exchange so the server returns its final error code.
    """

    def auth_object(challenge: Optional[bytes] = None) -> str:
        """Returns the XOAUTH2 initial response, or an empty reply to a challenge."""
        if challenge is not None:
            return ""
        return f"user={username}\x01auth=Bearer {access_token}\x01\x01"

    return auth_object


class EmailOAuth2Credentials(Block):
    """
    Block used to obtain OAuth2 access tokens for SMTP XOAUTH2 authentication,
    for example with Microsoft 365 or Gmail, where basic (password) SMTP
    authentication is disabled or discouraged.

    Use it in the `oauth2_credentials` field of `EmailServerCredentials`.

    Tokens are requested from `token_url` and cached until shortly before they
    expire. If `refresh_token` is set, the refresh token grant is used;
    otherwise the client credentials grant is used. Alternatively, a static
    `access_token` can be provided if tokens are managed outside of Prefect.

    Some identity providers, such as Microsoft, issue a new refresh token with
    each access token. If this block is saved under its own name, the new refresh
    token is written back to it, so it does not expire while it is in use.

    Attributes:
        token_url: The OAuth2 token endpoint of the identity provider.
        client_id: The client ID of the registered application.
        client_secret: The client secret of the registered application.
        refresh_token: A refresh token; selects the refresh token grant.
        scopes: The scopes to request.
        access_token: A static access token, used if `token_url` is not set.

    Example:
        Load stored OAuth2 credentials:
        ```python
        from prefect_email import EmailOAuth2Credentials
        oauth2_credentials_block = EmailOAuth2Credentials.load("BLOCK_NAME")
        ```

        Send email with Microsoft 365 through an app registration
        (client credentials grant):
        ```python
        from prefect_email import EmailOAuth2Credentials, EmailServerCredentials

        credentials = EmailServerCredentials(
            username="sender@example.com",
            smtp_server="office365",
            smtp_type="STARTTLS",
            oauth2_credentials=EmailOAuth2Credentials(
                token_url="https://login.microsoftonline.com/TENANT_ID/oauth2/v2.0/token",
                client_id="CLIENT_ID",
                client_secret="CLIENT_SECRET",
                scopes=["https://outlook.office365.com/.default"],
            ),
        )
        ```
    """  # noqa E501

    _block_type_name = "Email OAuth2 Credentials"
    _logo_url = "https://raw.githubusercontent.com/PrefectHQ/prefect/420d0d6a78bb6df1fc18bcf188fdad43c1d22ea9/assets/block-logos/email.png"  # noqa
    _documentation_url = "https://www.prefect.io/docs/integrations/prefect-email"  # noqa

    token_url: Optional[str] = Field(
        default=None,
        description=(
            "The OAuth2 token endpoint, e.g. "
            "'https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token' or "
            "'https://oauth2.googleapis.com/token'."
        ),
        title="Token URL",
    )
    client_id: Optional[str] = Field(
        default=None,
        description="The client ID of the registered application.",
        title="Client ID",
    )
    client_secret: Optional[SecretStr] = Field(
        default=None,
        description=(
            "The client secret of the registered application. "
            "Required for the client credentials grant."
        ),
    )
    refresh_token: Optional[SecretStr] = Field(
        default=None,
        description=(
            "A refresh token. If provided, the refresh token grant is used "
            "instead of the client credentials grant."
        ),
    )
    scopes: Optional[list[str]] = Field(
        default=None,
        description=(
            "The scopes to request, e.g. "
            "['https://outlook.office365.com/.default'] for Microsoft 365 or "
            "['https://mail.google.com/'] for Gmail."
        ),
    )
    access_token: Optional[SecretStr] = Field(
        default=None,
        description=(
            "A static access token. Used only if no token URL is provided; "
            "it is not refreshed when it expires."
        ),
    )

    _cached_access_token: Optional[str] = PrivateAttr(default=None)
    _cached_access_token_expires_at: float = PrivateAttr(default=0.0)

    @model_validator(mode="after")
    def _check_token_source(self):
        """
        Ensure there is enough configuration to obtain an access token.
        """
        if self.token_url is None:
            if self.access_token is None:
                raise ValueError("Either `token_url` or `access_token` must be set.")
            return self
        if self.client_id is None:
            raise ValueError("`client_id` is required when `token_url` is set.")
        if self.refresh_token is None and self.client_secret is None:
            raise ValueError(
                "`client_secret` is required for the client credentials grant; "
                "set `refresh_token` to use the refresh token grant instead."
            )
        return self

    def get_access_token(self) -> str:
        """
        Returns a valid access token, requesting a new one from the token
        endpoint if there is no cached token or it is about to expire.

        Returns:
            str: The access token.

        Example:
            Get an access token through the refresh token grant:
            ```python
            from prefect_email import EmailOAuth2Credentials

            oauth2_credentials = EmailOAuth2Credentials(
                token_url="https://oauth2.googleapis.com/token",
                client_id="CLIENT_ID",
                client_secret="CLIENT_SECRET",
                refresh_token="REFRESH_TOKEN",
            )
            access_token = oauth2_credentials.get_access_token()
            ```
        """
        if self.token_url is None:
            # fields can be reassigned after validation, so check again
            if self.access_token is None:
                raise ValueError("Either `token_url` or `access_token` must be set.")
            return self.access_token.get_secret_value()

        # refresh a minute early so the token does not expire mid-session
        if (
            self._cached_access_token is not None
            and time.monotonic() < self._cached_access_token_expires_at - 60
        ):
            return self._cached_access_token

        data = {"client_id": self.client_id}
        if self.client_secret is not None:
            data["client_secret"] = self.client_secret.get_secret_value()
        if self.refresh_token is not None:
            data["grant_type"] = "refresh_token"
            data["refresh_token"] = self.refresh_token.get_secret_value()
        else:
            data["grant_type"] = "client_credentials"
        if self.scopes:
            data["scope"] = " ".join(self.scopes)

        response = httpx.post(self.token_url, data=data, timeout=30)
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.is_error or "access_token" not in payload:
            error = payload.get("error_description") or payload.get("error")
            raise RuntimeError(
                f"Failed to obtain an OAuth2 access token from {self.token_url} "
                f"(HTTP {response.status_code}): {error or response.text}"
            )

        self._cached_access_token = payload["access_token"]
        self._cached_access_token_expires_at = time.monotonic() + float(
            payload.get("expires_in", 3600)
        )

        new_refresh_token = payload.get("refresh_token")
        if (
            self.refresh_token is not None
            and new_refresh_token
            and new_refresh_token != self.refresh_token.get_secret_value()
        ):
            self.refresh_token = SecretStr(new_refresh_token)
            self._persist_refresh_token(new_refresh_token)

        return self._cached_access_token

    def _persist_refresh_token(self, refresh_token: str) -> None:
        """
        Writes a new refresh token back to this block's document.

        Only the `refresh_token` field is updated, so concurrent changes to other
        fields are kept. A failure is logged rather than raised because the access
        token that was just issued is still usable.
        """
        try:
            logger = get_run_logger()
        except Exception:
            logger = internal_logger

        block_document_id = self._block_document_id
        if block_document_id is None:
            logger.warning(
                "The identity provider issued a new refresh token, but it cannot be "
                "stored because this `EmailOAuth2Credentials` block is not saved under "
                "its own name. The current refresh token will eventually expire."
            )
            return

        async def update_block_document() -> None:
            """Updates the field, logging instead of raising on failure."""
            try:
                async with get_client() as client:
                    await client.update_block_document(
                        block_document_id,
                        BlockDocumentUpdate(data={"refresh_token": refresh_token}),
                    )
            except Exception as exc:
                # API errors can echo the request body, so only log the error type
                logger.warning(
                    "Failed to store the new refresh token in block document %s: %s",
                    block_document_id,
                    type(exc).__name__,
                )

        run_coro_as_sync(update_block_document())


class EmailServerCredentials(Block):
    """
    Block used to manage generic email server authentication.
    It is recommended you use a
    [Google App Password](https://support.google.com/accounts/answer/185833)
    if you use Gmail, or `oauth2_credentials` if your provider requires OAuth2.

    Attributes:
        username: The username to use for authentication to the server.
            Unnecessary if SMTP login is not required.
        password: The password to use for authentication to the server.
            Unnecessary if SMTP login is not required.
        smtp_server: Either the hostname of the SMTP server, or one of the
            keys from the built-in SMTPServer Enum members, like "gmail".
        smtp_type: Either "SSL", "STARTTLS", or "INSECURE".
        smtp_port: If provided, overrides the smtp_type's default port number.
        verify: If `False`, SSL certificates will not be verified. Default to `True`.
        oauth2_credentials: If provided, authenticates with OAuth2 (XOAUTH2)
            as `username` instead of with the password.

    Example:
        Load stored email server credentials:
        ```python
        from prefect_email import EmailServerCredentials
        email_credentials_block = EmailServerCredentials.load("BLOCK_NAME")
        ```
    """  # noqa E501

    _block_type_name = "Email Server Credentials"
    _logo_url = "https://raw.githubusercontent.com/PrefectHQ/prefect/420d0d6a78bb6df1fc18bcf188fdad43c1d22ea9/assets/block-logos/email.png"  # noqa
    _documentation_url = "https://www.prefect.io/docs/integrations/prefect-email"  # noqa

    username: Optional[str] = Field(
        default=None,
        description=(
            "The username to use for authentication to the server. "
            "Unnecessary if SMTP login is not required."
        ),
    )
    password: SecretStr = Field(
        default_factory=partial(SecretStr, ""),
        description=(
            "The password to use for authentication to the server. "
            "Unnecessary if SMTP login is not required."
        ),
    )
    smtp_server: Union[SMTPServer, str] = Field(
        default=SMTPServer.GMAIL,
        description=(
            "Either the hostname of the SMTP server, or one of the "
            "keys from the built-in SMTPServer Enum members, like 'gmail'."
        ),
        title="SMTP Server",
    )
    smtp_type: Union[SMTPType, str] = Field(
        default=SMTPType.SSL,
        description=("Either 'SSL', 'STARTTLS', or 'INSECURE'."),
        title="SMTP Type",
    )
    smtp_port: Optional[int] = Field(
        default=None,
        description=("If provided, overrides the smtp_type's default port number."),
        title="SMTP Port",
    )

    verify: Optional[bool] = Field(
        default=True,
        description=(
            "If `False`, SSL certificates will not be verified. Default to `True`."
        ),
    )

    oauth2_credentials: Optional[EmailOAuth2Credentials] = Field(
        default=None,
        description=(
            "If provided, authenticates with OAuth2 (XOAUTH2) as `username` "
            "instead of with the password."
        ),
        title="OAuth2 Credentials",
    )

    @field_validator("smtp_server", mode="before")
    def _cast_smtp_server(cls, value: str):
        """
        Cast the smtp_server to an SMTPServer Enum member, if valid.
        """
        return _cast_to_enum(value, SMTPServer)

    @field_validator("smtp_type", mode="before")
    @classmethod
    def _cast_smtp_type(cls, value: str):
        """
        Cast the smtp_type to an SMTPType Enum member, if valid.
        """
        if isinstance(value, int):
            return SMTPType(value)
        return _cast_to_enum(value, SMTPType, restrict=True)

    @model_validator(mode="after")
    def _check_oauth2_credentials(self):
        """
        Ensure OAuth2 is configured unambiguously.
        """
        if self.oauth2_credentials is None:
            return self
        if not self.username:
            raise ValueError("`username` is required for OAuth2 authentication.")
        if self.password.get_secret_value():
            raise ValueError("Set either `password` or `oauth2_credentials`, not both.")
        return self

    def get_server(self) -> SMTP:
        """
        Gets an authenticated SMTP server.

        Returns:
            SMTP: An authenticated SMTP server.

        Example:
            Gets a GMail SMTP server through defaults.
            ```python
            from prefect import flow
            from prefect_email import EmailServerCredentials

            @flow
            def example_get_server_flow():
                email_server_credentials = EmailServerCredentials(
                    username="username@gmail.com",
                    password="password",
                )
                server = email_server_credentials.get_server()
                return server

            example_get_server_flow()
            ```
        """
        smtp_server = self.smtp_server
        if isinstance(smtp_server, SMTPServer):
            smtp_server = smtp_server.value

        smtp_type = self.smtp_type
        smtp_port = self.smtp_port
        if smtp_port is None:
            smtp_port = smtp_type.value

        if smtp_type == SMTPType.INSECURE:
            server = SMTP(smtp_server, smtp_port)
        else:
            context = (
                ssl.create_default_context()
                if self.verify
                else ssl._create_unverified_context(protocol=ssl.PROTOCOL_TLS_CLIENT)
            )
            if smtp_type == SMTPType.SSL:
                server = SMTP_SSL(smtp_server, smtp_port, context=context)
            elif smtp_type == SMTPType.STARTTLS:
                server = SMTP(smtp_server, smtp_port)
                server.starttls(context=context)
        if self.username is not None:
            if not self.verify or smtp_type == SMTPType.INSECURE:
                try:
                    logger = get_run_logger()
                except Exception:
                    logger = internal_logger
                logger.warning(
                    """SMTP login is not secure without a verified SSL/TLS or SECURE connection. 
                    Without such a connection, the password may be sent in plain text, 
                    making it vulnerable to interception."""
                )
            if self.oauth2_credentials is not None:
                # unlike `login`, `auth` does not send EHLO first; servers then
                # reply 503, which `auth` treats as success without logging in
                server.ehlo_or_helo_if_needed()
                server.auth(
                    "XOAUTH2",
                    _xoauth2_auth_object(
                        self.username, self.oauth2_credentials.get_access_token()
                    ),
                )
            else:
                server.login(self.username, self.password.get_secret_value())

        return server
