from __future__ import annotations

import asyncio
import ssl
import time
from collections.abc import Mapping
from typing import Any

from azure.core.credentials import AccessToken
from azure.identity.aio import DefaultAzureCredential

# `register_hook` graduated to `prefect.plugins` once the system reached GA.
# Fall back to the experimental path so this entry point keeps loading on
# older Prefect releases that pre-date the GA promotion.
try:
    from prefect.plugins import register_hook
except ImportError:  # pragma: no cover - exercised on older Prefect installs
    from prefect._experimental.plugins import register_hook

from prefect_azure.settings import AzureSettings

# Microsoft Entra scope for Azure Database for PostgreSQL authentication.
OSSRDBMS_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"


@register_hook
def set_database_connection_params(
    connection_url: str, settings: Any
) -> Mapping[str, Any]:
    """Provide Microsoft Entra ID (managed identity) auth params for Postgres.

    Prefect calls this hook when building its server database engine and merges
    the returned mapping into asyncpg's `connect_args`. When managed-identity auth
    is enabled (`AzureSettings().postgres.managed_identity.enabled`), this returns
    a `password` callable that mints a short-lived Entra token via
    `DefaultAzureCredential` and an SSL context. asyncpg invokes the callable on
    every new connection, so tokens refresh automatically and no database password
    is required. Returns an empty mapping when the feature is disabled.

    Args:
        connection_url: The database connection URL (unused; the username and host
            come from the URL Prefect already built).
        settings: The current Prefect settings (unused; integration settings are
            read from `AzureSettings`).

    Returns:
        A mapping of asyncpg connection parameters to merge into `connect_args`,
        or an empty mapping when managed-identity auth is disabled.
    """
    mi_settings = AzureSettings().postgres.managed_identity

    if not mi_settings.enabled:
        return {}

    connect_args: dict[str, Any] = {}

    # Cache the token per engine, but close each credential as soon as its token
    # is acquired. This releases its async HTTP session even for short-lived CLI
    # processes and servers terminated without event-loop shutdown callbacks.
    token: AccessToken | None = None
    token_lock = asyncio.Lock()
    refresh_margin_seconds = 300

    retry_after = 0.0

    async def get_token() -> str:
        nonlocal token, retry_after
        async with token_lock:
            now = time.time()
            if token is not None and (
                token.expires_on > now + refresh_margin_seconds or now < retry_after
            ):
                return token.token

            async with DefaultAzureCredential(
                managed_identity_client_id=mi_settings.client_id
            ) as credential:
                try:
                    token = await credential.get_token(OSSRDBMS_SCOPE)
                except Exception:
                    # An attempted refresh can outlast the cached token.
                    now = time.time()
                    if token is None or now >= token.expires_on:
                        raise
                    # Let waiting connections share the fallback, but never
                    # postpone acquisition past the token's actual expiry.
                    retry_after = min(now + 30, token.expires_on)
                    return token.token
            retry_after = 0.0
            return token.token

    # Microsoft Entra authentication requires SSL.
    # Use create_default_context() for secure defaults (cert verification enabled).
    connect_args["ssl"] = ssl.create_default_context()
    connect_args["password"] = get_token

    return connect_args
