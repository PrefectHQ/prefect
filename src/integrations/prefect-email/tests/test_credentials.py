import base64
import socketserver
import threading
import time

import httpx
import pytest
from prefect_email.credentials import (
    EmailOAuth2Credentials,
    EmailServerCredentials,
    SMTPServer,
    SMTPType,
    _cast_to_enum,
    _xoauth2_auth_object,
)

from prefect import flow, task


@pytest.mark.parametrize("obj", ["gmail", "Gmail", "GMAIL", SMTPServer.GMAIL])
def test_cast_to_enum(obj):
    assert _cast_to_enum(obj, SMTPServer, restrict=False) == SMTPServer.GMAIL


@pytest.mark.parametrize("obj", ["smtp.prefect.io", "smtp.gmail.com"])
def test_cast_to_enum_no_restrict_server(obj):
    assert _cast_to_enum(obj, SMTPServer, restrict=False) == obj


@pytest.mark.parametrize("obj", ["ssl", "Ssl", "SSL", SMTPType.SSL])
def test_cast_to_enum_restrict_type(obj):
    assert _cast_to_enum(obj, SMTPType, restrict=True) == SMTPType.SSL


def test_cast_to_enum_restrict_error():
    with pytest.raises(ValueError):
        _cast_to_enum("Invalid", SMTPType, restrict=True)


@pytest.mark.parametrize(
    "smtp_server", ["gmail", "GMAIL", "smtp.gmail.com", "SMTP.GMAIL.COM"]
)
@pytest.mark.parametrize(
    "smtp_type, smtp_port",
    [
        ("SSL", 465),
        ("STARTTLS", 587),
        ("ssl", 465),
        ("StartTLS", 587),
        ("insecure", 25),
    ],
)
def test_email_server_credentials_get_server(smtp_server, smtp_type, smtp_port, smtp):
    server = EmailServerCredentials(
        username="username",
        password="password",
        smtp_server=smtp_server,
        smtp_type=smtp_type,
    ).get_server()
    if smtp_type.lower() != "insecure":
        assert server.username == "username"
        assert server.password == "password"
    assert server.server.lower() == "smtp.gmail.com"
    assert server.port == smtp_port


def test_email_server_credentials_get_server_error(smtp):
    with pytest.raises(ValueError):
        EmailServerCredentials(
            username="username", password="password", smtp_type="INVALID"
        ).get_server()


def test_email_server_credentials_override_smtp_port(smtp):
    server = EmailServerCredentials(
        username="username",
        password="password",
        smtp_server=SMTPServer.GMAIL,
        smtp_type=SMTPType.SSL,
        smtp_port=1234,
    ).get_server()
    assert server.port == 1234


def test_email_server_credentials_defaults(smtp):
    server = EmailServerCredentials().get_server()
    assert server.server.lower() == "smtp.gmail.com"
    assert server.port == 465


@pytest.mark.parametrize("smtp_type", [SMTPType.STARTTLS, "STARTTLS", 587])
def test_email_service_credentials_roundtrip_smtp_type_enum(smtp, smtp_type):
    email_server_credentials = EmailServerCredentials(
        smtp_server="us-smtp-outbound-1.mimecast.com",
        smtp_type=smtp_type,
        username="username",
        password="password",
    )
    email_server_credentials.save("email-credentials", overwrite=True)
    credentials = EmailServerCredentials.load("email-credentials")
    assert credentials.smtp_type == SMTPType.STARTTLS
    server = credentials.get_server()
    assert server.port == 587


@pytest.mark.parametrize("smtp_type", [SMTPType.STARTTLS, "STARTTLS", 587])
@pytest.mark.parametrize("verify", [False])
def test_email_service_credentials_unverified_context(smtp, smtp_type, verify):
    email_server_credentials = EmailServerCredentials(
        smtp_server="us-smtp-outbound-1.mimecast.com",
        smtp_type=smtp_type,
        username="username",
        password="password",
        verify=verify,
    )
    email_server_credentials.save("email-credentials", overwrite=True)
    credentials = EmailServerCredentials.load("email-credentials")
    assert credentials.smtp_type == SMTPType.STARTTLS
    assert credentials.verify is False
    server = credentials.get_server()
    assert server.port == 587


class StrictSMTPHandler(socketserver.StreamRequestHandler):
    """Like real servers: AUTH needs a prior EHLO, MAIL needs a prior AUTH."""

    def reply(self, line):
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self):
        greeted = authenticated = False
        self.reply("220 test ESMTP")
        for raw in self.rfile:
            command = raw.decode().strip()
            verb = command.split(" ")[0].upper()
            if verb == "EHLO":
                greeted = True
                self.reply("250-test\r\n250 AUTH XOAUTH2")
            elif verb == "AUTH" and not greeted:
                self.reply("503 5.5.2 Send hello first")
            elif verb == "AUTH":
                auth_string = base64.b64decode(command.split(" ")[2]).decode()
                self.server.auth_strings.append(auth_string)
                authenticated = True
                self.reply("235 2.7.0 Authentication successful")
            elif verb == "MAIL" and not authenticated:
                self.reply("530 5.7.57 Client not authenticated to send mail")
            elif verb == "QUIT":
                self.reply("221 Bye")
                return
            else:
                self.reply("250 OK")


class TokenEndpoint(list):
    """Fake OAuth2 token endpoint; records the requests it receives."""

    def __init__(self):
        super().__init__()
        self.responses = []

    def respond_with(self, response):
        self.responses.append(response)

    def post(self, url, data, timeout):
        self.append({"url": url, "data": data})
        status_code, payload = self.responses.pop(0)
        return httpx.Response(
            status_code, json=payload, request=httpx.Request("POST", url)
        )


class TestOAuth2:
    @pytest.fixture
    def token_endpoint(self, monkeypatch):
        token_endpoint = TokenEndpoint()
        monkeypatch.setattr(httpx, "post", token_endpoint.post)
        return token_endpoint

    def test_get_server_authenticates_with_xoauth2(self, smtp):
        server = EmailServerCredentials(
            username="sender@example.com",
            smtp_server="office365",
            smtp_type="STARTTLS",
            oauth2_credentials=EmailOAuth2Credentials(access_token="my-token"),
        ).get_server()

        assert server.server == "smtp.office365.com"
        assert server.port == 587
        assert server.auth_mechanism == "XOAUTH2"
        assert (
            server.auth_initial_response
            == "user=sender@example.com\x01auth=Bearer my-token\x01\x01"
        )
        assert "password" not in vars(server)

    @pytest.fixture
    def strict_smtp_server(self):
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), StrictSMTPHandler)
        server.daemon_threads = True
        server.auth_strings = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield server
        server.shutdown()
        server.server_close()

    def test_get_server_is_authenticated_for_sending(self, strict_smtp_server):
        credentials = EmailServerCredentials(
            username="sender@example.com",
            smtp_server="127.0.0.1",
            smtp_type="INSECURE",
            smtp_port=strict_smtp_server.server_address[1],
            oauth2_credentials=EmailOAuth2Credentials(access_token="my-token"),
        )

        with credentials.get_server() as server:
            code, _ = server.mail("sender@example.com")

        assert code == 250
        assert strict_smtp_server.auth_strings == [
            "user=sender@example.com\x01auth=Bearer my-token\x01\x01"
        ]

    def test_xoauth2_answers_error_challenge_with_empty_response(self):
        auth_object = _xoauth2_auth_object("sender@example.com", "my-token")
        assert auth_object(b'{"status":"401"}') == ""

    def test_client_credentials_grant(self, token_endpoint):
        token_endpoint.respond_with(
            (200, {"access_token": "fetched-token", "expires_in": 3600})
        )
        oauth2_credentials = EmailOAuth2Credentials(
            token_url="https://login.example.com/token",
            client_id="client-id",
            client_secret="client-secret",
            scopes=["https://outlook.office365.com/.default"],
        )

        assert oauth2_credentials.get_access_token() == "fetched-token"
        assert token_endpoint == [
            {
                "url": "https://login.example.com/token",
                "data": {
                    "client_id": "client-id",
                    "client_secret": "client-secret",
                    "grant_type": "client_credentials",
                    "scope": "https://outlook.office365.com/.default",
                },
            }
        ]

    def test_refresh_token_grant(self, token_endpoint):
        token_endpoint.respond_with((200, {"access_token": "fetched-token"}))
        oauth2_credentials = EmailOAuth2Credentials(
            token_url="https://oauth2.googleapis.com/token",
            client_id="client-id",
            client_secret="client-secret",
            refresh_token="refresh-token",
        )

        assert oauth2_credentials.get_access_token() == "fetched-token"
        assert token_endpoint[0]["data"] == {
            "client_id": "client-id",
            "client_secret": "client-secret",
            "grant_type": "refresh_token",
            "refresh_token": "refresh-token",
        }

    def test_access_token_is_cached_until_shortly_before_expiry(
        self, token_endpoint, monkeypatch
    ):
        now = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: now)
        token_endpoint.respond_with((200, {"access_token": "first", "expires_in": 600}))
        token_endpoint.respond_with((200, {"access_token": "second"}))
        oauth2_credentials = EmailOAuth2Credentials(
            token_url="https://login.example.com/token",
            client_id="client-id",
            client_secret="client-secret",
        )

        assert oauth2_credentials.get_access_token() == "first"
        now += 500
        assert oauth2_credentials.get_access_token() == "first"
        now += 50
        assert oauth2_credentials.get_access_token() == "second"
        assert len(token_endpoint) == 2

    def test_token_endpoint_error_is_raised(self, token_endpoint):
        token_endpoint.respond_with(
            (400, {"error": "invalid_client", "error_description": "Bad secret."})
        )
        oauth2_credentials = EmailOAuth2Credentials(
            token_url="https://login.example.com/token",
            client_id="client-id",
            client_secret="client-secret",
        )

        with pytest.raises(RuntimeError, match=r"HTTP 400\): Bad secret\."):
            oauth2_credentials.get_access_token()

    def test_get_server_uses_fetched_token(self, smtp, token_endpoint):
        token_endpoint.respond_with((200, {"access_token": "fetched-token"}))
        server = EmailServerCredentials(
            username="sender@example.com",
            oauth2_credentials=EmailOAuth2Credentials(
                token_url="https://login.example.com/token",
                client_id="client-id",
                client_secret="client-secret",
            ),
        ).get_server()

        assert "auth=Bearer fetched-token" in server.auth_initial_response

    @pytest.mark.parametrize(
        "kwargs, match",
        [
            ({}, "Either `token_url` or `access_token`"),
            ({"token_url": "https://login.example.com/token"}, "`client_id`"),
            (
                {"token_url": "https://login.example.com/token", "client_id": "id"},
                "`client_secret`",
            ),
        ],
    )
    def test_oauth2_credentials_validation(self, kwargs, match):
        with pytest.raises(ValueError, match=match):
            EmailOAuth2Credentials(**kwargs)

    def test_oauth2_requires_username(self):
        with pytest.raises(ValueError, match="`username` is required"):
            EmailServerCredentials(
                oauth2_credentials=EmailOAuth2Credentials(access_token="token")
            )

    def test_oauth2_and_password_are_mutually_exclusive(self):
        with pytest.raises(ValueError, match="not both"):
            EmailServerCredentials(
                username="sender@example.com",
                password="password",
                oauth2_credentials=EmailOAuth2Credentials(access_token="token"),
            )

    def test_roundtrip_with_oauth2_credentials(self, smtp):
        EmailServerCredentials(
            username="sender@example.com",
            smtp_server="office365",
            smtp_type="STARTTLS",
            oauth2_credentials=EmailOAuth2Credentials(
                token_url="https://login.example.com/token",
                client_id="client-id",
                client_secret="client-secret",
                scopes=["https://outlook.office365.com/.default"],
            ),
        ).save("email-oauth2-credentials", overwrite=True)

        credentials = EmailServerCredentials.load("email-oauth2-credentials")

        oauth2_credentials = credentials.oauth2_credentials
        assert oauth2_credentials.client_id == "client-id"
        assert oauth2_credentials.client_secret.get_secret_value() == "client-secret"
        assert oauth2_credentials.scopes == ["https://outlook.office365.com/.default"]

    @pytest.fixture
    def saved_credentials(self):
        """Server credentials that reference a separately saved OAuth2 block."""
        oauth2_credentials = EmailOAuth2Credentials(
            token_url="https://login.example.com/token",
            client_id="client-id",
            refresh_token="old-refresh-token",
        )
        oauth2_credentials.save("rotating-oauth2", overwrite=True)
        EmailServerCredentials(
            username="sender@example.com", oauth2_credentials=oauth2_credentials
        ).save("rotating-server", overwrite=True)
        return EmailServerCredentials.load("rotating-server")

    def test_new_refresh_token_is_written_back(
        self, smtp, token_endpoint, saved_credentials
    ):
        token_endpoint.respond_with(
            (200, {"access_token": "a", "refresh_token": "new-refresh-token"})
        )
        # changed elsewhere after the block was loaded; must not be reverted
        changed = EmailOAuth2Credentials.load("rotating-oauth2")
        changed.client_id = "new-client-id"
        changed.save("rotating-oauth2", overwrite=True)

        saved_credentials.get_server()

        stored = EmailServerCredentials.load("rotating-server").oauth2_credentials
        assert stored.refresh_token.get_secret_value() == "new-refresh-token"
        assert stored.client_id == "new-client-id"

    async def test_new_refresh_token_is_written_back_from_task(
        self, smtp, token_endpoint, saved_credentials
    ):
        token_endpoint.respond_with(
            (200, {"access_token": "a", "refresh_token": "new-refresh-token"})
        )

        @task
        async def log_in(credentials):
            credentials.get_server()

        @flow
        async def send_mail(credentials: EmailServerCredentials):
            await log_in(credentials)

        await send_mail(saved_credentials)

        stored = await EmailOAuth2Credentials.load("rotating-oauth2")
        assert stored.refresh_token.get_secret_value() == "new-refresh-token"

    def test_failed_write_back_does_not_prevent_login(
        self, smtp, token_endpoint, saved_credentials, monkeypatch, caplog
    ):
        def get_client():
            raise RuntimeError("request body: new-refresh-token")

        monkeypatch.setattr("prefect_email.credentials.get_client", get_client)
        token_endpoint.respond_with(
            (200, {"access_token": "a", "refresh_token": "new-refresh-token"})
        )

        server = saved_credentials.get_server()

        assert "auth=Bearer a" in server.auth_initial_response
        assert "Failed to store the new refresh token" in caplog.text
        assert "new-refresh-token" not in caplog.text

    def test_unsaved_block_warns_and_uses_new_refresh_token(
        self, token_endpoint, caplog
    ):
        token_endpoint.respond_with(
            (200, {"access_token": "a", "refresh_token": "second", "expires_in": 0})
        )
        token_endpoint.respond_with((200, {"access_token": "b"}))
        oauth2_credentials = EmailOAuth2Credentials(
            token_url="https://login.example.com/token",
            client_id="client-id",
            refresh_token="first",
        )

        oauth2_credentials.get_access_token()
        oauth2_credentials.get_access_token()

        assert "not saved under its own name" in caplog.text
        assert token_endpoint[1]["data"]["refresh_token"] == "second"
