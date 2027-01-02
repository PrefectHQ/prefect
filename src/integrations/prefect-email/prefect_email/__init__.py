from . import _version
from .credentials import (
    EmailOAuth2Credentials,
    EmailServerCredentials,
    SMTPServer,
    SMTPType,
)
from .message import email_send_message

__version__ = _version.__version__

__all__ = [
    "EmailOAuth2Credentials",
    "EmailServerCredentials",
    "SMTPServer",
    "SMTPType",
    "email_send_message",
]
