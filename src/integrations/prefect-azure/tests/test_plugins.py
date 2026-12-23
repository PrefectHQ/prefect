import asyncio
import ssl
from unittest.mock import AsyncMock, MagicMock

import pytest
from azure.core.credentials import AccessToken
from prefect_azure.plugins import set_database_connection_params

OSSRDBMS_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"


@pytest.fixture
def mock_mi_disabled(monkeypatch):
    settings = MagicMock()
    settings.postgres.managed_identity.enabled = False
    monkeypatch.setattr("prefect_azure.plugins.AzureSettings", lambda: settings)
    return settings


@pytest.fixture
def mock_mi_enabled(monkeypatch):
    settings = MagicMock()
    settings.postgres.managed_identity.enabled = True
    settings.postgres.managed_identity.client_id = None
    monkeypatch.setattr("prefect_azure.plugins.AzureSettings", lambda: settings)
    return settings


@pytest.fixture
def mock_credential(monkeypatch):
    credential = MagicMock()
    credential.__aenter__ = AsyncMock(return_value=credential)
    credential.__aexit__ = AsyncMock(return_value=False)
    credential.get_token = AsyncMock(return_value=AccessToken("fake-token", 10000))
    factory = MagicMock(return_value=credential)
    monkeypatch.setattr("prefect_azure.plugins.DefaultAzureCredential", factory)
    monkeypatch.setattr("prefect_azure.plugins.time.time", lambda: 1000)
    return factory, credential


def test_set_database_connection_params_disabled(mock_mi_disabled):
    params = set_database_connection_params(
        connection_url="postgresql+asyncpg://user@localhost/db", settings=None
    )
    assert params == {}


def test_set_database_connection_params_enabled(mock_mi_enabled, mock_credential):
    params = set_database_connection_params(
        connection_url="postgresql+asyncpg://user@localhost:5432/db", settings=None
    )
    assert callable(params["password"])
    assert params["ssl"].check_hostname is True
    assert params["ssl"].verify_mode == ssl.CERT_REQUIRED


async def test_token_is_cached_and_credential_closed(mock_mi_enabled, mock_credential):
    factory, credential = mock_credential
    get_token = set_database_connection_params("postgresql://user@host/db", None)[
        "password"
    ]

    assert (
        await asyncio.gather(*(get_token() for _ in range(10))) == ["fake-token"] * 10
    )
    factory.assert_called_once_with(managed_identity_client_id=None)
    credential.get_token.assert_awaited_once_with(OSSRDBMS_SCOPE)
    credential.__aexit__.assert_awaited_once()


async def test_token_is_refreshed_before_expiration(
    monkeypatch, mock_mi_enabled, mock_credential
):
    factory, credential = mock_credential
    credential.get_token.side_effect = [
        AccessToken("first", 1500),
        AccessToken("second", 5000),
    ]
    get_token = set_database_connection_params("postgresql://user@host/db", None)[
        "password"
    ]
    assert await get_token() == "first"
    monkeypatch.setattr("prefect_azure.plugins.time.time", lambda: 1200)
    assert await get_token() == "second"
    assert factory.call_count == 2
    assert credential.__aexit__.await_count == 2


async def test_credential_closed_when_token_request_fails(
    mock_mi_enabled, mock_credential
):
    _, credential = mock_credential
    credential.get_token.side_effect = RuntimeError("authentication failed")
    get_token = set_database_connection_params("postgresql://user@host/db", None)[
        "password"
    ]
    with pytest.raises(RuntimeError, match="authentication failed"):
        await get_token()
    credential.__aexit__.assert_awaited_once()


async def test_client_id_forwarded_to_credential(mock_mi_enabled, mock_credential):
    factory, _ = mock_credential
    mock_mi_enabled.postgres.managed_identity.client_id = "user-assigned-client-id"
    get_token = set_database_connection_params("postgresql://user@host/db", None)[
        "password"
    ]
    await get_token()
    factory.assert_called_once_with(
        managed_identity_client_id="user-assigned-client-id"
    )


@pytest.mark.parametrize("now", [1760, 1999])
async def test_failed_refresh_shares_valid_token_until_retry_or_expiry(
    monkeypatch, mock_mi_enabled, mock_credential, now
):
    _, credential = mock_credential
    credential.get_token.side_effect = [
        AccessToken("cached", 2000),
        RuntimeError("outage"),
        RuntimeError("still down"),
        AccessToken("new", 5000),
    ]
    get_token = set_database_connection_params("postgresql://user@host/db", None)[
        "password"
    ]
    assert await get_token() == "cached"
    monkeypatch.setattr("prefect_azure.plugins.time.time", lambda: now)
    assert await asyncio.gather(*(get_token() for _ in range(3))) == ["cached"] * 3
    assert credential.get_token.await_count == credential.__aexit__.await_count == 2

    now += 1 if now == 1999 else 30
    if now == 2000:
        with pytest.raises(RuntimeError, match="still down"):
            await get_token()
    else:
        assert await get_token() == "cached"
        now += 30
    assert await get_token() == "new"
    assert credential.get_token.await_count == credential.__aexit__.await_count == 4
