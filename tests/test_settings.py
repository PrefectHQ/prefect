from __future__ import annotations

import builtins
import copy
import json
import os
import sys
import textwrap
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, ClassVar, Generator

import pydantic
import pydantic_settings
import pytest
import toml
from cachetools import TTLCache
from packaging.version import Version
from pydantic_core import to_jsonable_python
from pydantic_settings import SettingsConfigDict
from sqlalchemy import make_url

import prefect.context
import prefect.settings
from prefect.exceptions import ProfileSettingsValidationError
from prefect.settings import (
    PREFECT_API_DATABASE_DRIVER,
    PREFECT_API_DATABASE_HOST,
    PREFECT_API_DATABASE_NAME,
    PREFECT_API_DATABASE_PASSWORD,
    PREFECT_API_DATABASE_PORT,
    PREFECT_API_DATABASE_TIMEOUT,
    PREFECT_API_DATABASE_USER,
    PREFECT_API_KEY,
    PREFECT_API_URL,
    PREFECT_CLIENT_CUSTOM_HEADERS,
    PREFECT_CLIENT_RETRY_EXTRA_CODES,
    PREFECT_CLOUD_API_URL,
    PREFECT_CLOUD_UI_URL,
    PREFECT_DEBUG_MODE,
    PREFECT_HOME,
    PREFECT_LOGGING_EXTRA_LOGGERS,
    PREFECT_LOGGING_LEVEL,
    PREFECT_LOGGING_SERVER_LEVEL,
    PREFECT_PROFILES_PATH,
    PREFECT_SERVER_ALLOW_EPHEMERAL_MODE,
    PREFECT_SERVER_API_HOST,
    PREFECT_SERVER_API_PORT,
    PREFECT_SERVER_DATABASE_CONNECTION_URL,
    PREFECT_SERVER_DATABASE_TIMEOUT,
    PREFECT_SERVER_EPHEMERAL_ENABLED,
    PREFECT_SERVER_LOGGING_LEVEL,
    PREFECT_TASK_DEFAULT_RETRY_DELAY_SECONDS,
    PREFECT_TEST_MODE,
    PREFECT_TEST_SETTING,
    PREFECT_UI_API_URL,
    PREFECT_UI_URL,
    PREFECT_UNIT_TEST_MODE,
    PREFECT_WORKER_DEBUG_MODE,
    Profile,
    ProfilesCollection,
    Settings,
    get_current_settings,
    load_profile,
    load_profiles,
    save_profiles,
    temporary_settings,
    update_current_profile,
)
from prefect.settings.base import (
    PrefectBaseSettings,
    _to_environment_variable_value,
    build_settings_config,
)
from prefect.settings.constants import DEFAULT_PROFILES_PATH
from prefect.settings.legacy import (
    Setting,
    _env_var_to_accessor,
    _get_settings_fields,
    _get_valid_setting_names,
)
from prefect.settings.models.api import APISettings
from prefect.settings.models.client import ClientSettings
from prefect.settings.models.flows import FlowsSettings
from prefect.settings.models.logging import LoggingSettings
from prefect.settings.models.results import ResultsSettings
from prefect.settings.models.root import _get_settings_accessors
from prefect.settings.models.server import ServerSettings
from prefect.settings.models.server.api import ServerAPISettings
from prefect.settings.models.server.database import (
    ServerDatabaseSettings,
    SQLAlchemySettings,
)
from prefect.settings.profiles import _cast_settings
from prefect.settings.sources import (
    PrefectTomlConfigSettingsSource,
    PyprojectTomlConfigSettingsSource,
    _is_profile_recovery_command,
    _read_toml_file,
)
from prefect.utilities.collections import get_from_dict, set_in_dict
from prefect.utilities.filesystem import tmpchdir

SUPPORTED_SETTINGS = {
    "PREFECT_API_AUTH_STRING": {"test_value": "admin:admin"},
    "PREFECT_API_BLOCKS_REGISTER_ON_START": {"test_value": True, "legacy": True},
    "PREFECT_API_DATABASE_CONNECTION_TIMEOUT": {"test_value": 10.0, "legacy": True},
    "PREFECT_API_DATABASE_CONNECTION_URL": {"test_value": "sqlite:///", "legacy": True},
    "PREFECT_API_DATABASE_DRIVER": {"test_value": "sqlite+aiosqlite", "legacy": True},
    "PREFECT_API_DATABASE_ECHO": {"test_value": True, "legacy": True},
    "PREFECT_API_DATABASE_HOST": {"test_value": "localhost", "legacy": True},
    "PREFECT_API_DATABASE_MIGRATE_ON_START": {"test_value": True, "legacy": True},
    "PREFECT_API_DATABASE_NAME": {"test_value": "prefect", "legacy": True},
    "PREFECT_API_DATABASE_PASSWORD": {"test_value": "password", "legacy": True},
    "PREFECT_API_DATABASE_PORT": {"test_value": 5432, "legacy": True},
    "PREFECT_API_DATABASE_TIMEOUT": {"test_value": 10.0, "legacy": True},
    "PREFECT_API_DATABASE_USER": {"test_value": "user", "legacy": True},
    "PREFECT_API_DEFAULT_LIMIT": {"test_value": 100, "legacy": True},
    "PREFECT_API_ENABLE_HTTP2": {"test_value": True},
    "PREFECT_API_ENABLE_METRICS": {"test_value": True, "legacy": True},
    "PREFECT_API_EVENTS_RELATED_RESOURCE_CACHE_TTL": {
        "test_value": timedelta(minutes=6),
        "legacy": True,
    },
    "PREFECT_API_EVENTS_STREAM_OUT_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_API_KEY": {"test_value": "key"},
    "PREFECT_API_LOG_RETRYABLE_ERRORS": {"test_value": True, "legacy": True},
    "PREFECT_API_MAX_FLOW_RUN_GRAPH_ARTIFACTS": {"test_value": 10, "legacy": True},
    "PREFECT_API_MAX_FLOW_RUN_GRAPH_NODES": {"test_value": 100, "legacy": True},
    "PREFECT_API_REQUEST_TIMEOUT": {"test_value": 10.0},
    "PREFECT_API_SERVICES_CANCELLATION_CLEANUP_ENABLED": {
        "test_value": True,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_CANCELLATION_CLEANUP_LOOP_SECONDS": {
        "test_value": 10.0,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_EVENT_LOGGER_ENABLED": {
        "test_value": True,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_EVENT_PERSISTER_BATCH_SIZE": {
        "test_value": 100,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_EVENT_PERSISTER_READ_BATCH_SIZE": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_EVENT_PERSISTER_ENABLED": {
        "test_value": True,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_EVENT_PERSISTER_FLUSH_INTERVAL": {
        "test_value": 10.0,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_FOREMAN_DEPLOYMENT_LAST_POLLED_TIMEOUT_SECONDS": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_FOREMAN_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_API_SERVICES_FOREMAN_FALLBACK_HEARTBEAT_INTERVAL_SECONDS": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_FOREMAN_INACTIVITY_HEARTBEAT_MULTIPLE": {
        "test_value": 2,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_FOREMAN_LOOP_SECONDS": {"test_value": 10.0, "legacy": True},
    "PREFECT_API_SERVICES_FOREMAN_WORK_QUEUE_LAST_POLLED_TIMEOUT_SECONDS": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_LATE_RUNS_AFTER_SECONDS": {
        "test_value": timedelta(seconds=20),
        "legacy": True,
    },
    "PREFECT_API_SERVICES_LATE_RUNS_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_API_SERVICES_LATE_RUNS_LOOP_SECONDS": {"test_value": 10.0, "legacy": True},
    "PREFECT_API_SERVICES_PAUSE_EXPIRATIONS_ENABLED": {
        "test_value": True,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_PAUSE_EXPIRATIONS_LOOP_SECONDS": {
        "test_value": 10.0,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_SCHEDULER_DEPLOYMENT_BATCH_SIZE": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_SCHEDULER_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_API_SERVICES_SCHEDULER_INSERT_BATCH_SIZE": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_SCHEDULER_LOOP_SECONDS": {
        "test_value": 10.0,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_SCHEDULER_MAX_RUNS": {"test_value": 10, "legacy": True},
    "PREFECT_API_SERVICES_SCHEDULER_MAX_SCHEDULED_TIME": {
        "test_value": timedelta(hours=10),
        "legacy": True,
    },
    "PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS": {"test_value": 10, "legacy": True},
    "PREFECT_API_SERVICES_SCHEDULER_MIN_SCHEDULED_TIME": {
        "test_value": timedelta(minutes=10),
        "legacy": True,
    },
    "PREFECT_API_SERVICES_TASK_RUN_RECORDER_ENABLED": {
        "test_value": True,
        "legacy": True,
    },
    "PREFECT_API_SERVICES_TRIGGERS_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_API_SSL_CERT_FILE": {"test_value": "/path/to/cert"},
    "PREFECT_API_TASK_CACHE_KEY_MAX_LENGTH": {"test_value": 10, "legacy": True},
    "PREFECT_API_TLS_INSECURE_SKIP_VERIFY": {"test_value": True},
    "PREFECT_API_URL": {"test_value": "https://api.prefect.io"},
    "PREFECT_CLIENT_CSRF_SUPPORT_ENABLED": {"test_value": True},
    "PREFECT_CLIENT_CUSTOM_HEADERS": {"test_value": '{"X-CUSTOM": "foobar"}'},
    "PREFECT_CLIENT_ENABLE_METRICS": {"test_value": True, "legacy": True},
    "PREFECT_CLIENT_MAX_RETRIES": {"test_value": 3},
    "PREFECT_CLIENT_METRICS_ENABLED": {
        "test_value": True,
    },
    "PREFECT_CLIENT_METRICS_PORT": {"test_value": 9000},
    "PREFECT_CLIENT_RETRY_EXTRA_CODES": {"test_value": {400, 300}},
    "PREFECT_CLIENT_SERVER_VERSION_CHECK_ENABLED": {"test_value": False},
    "PREFECT_CLIENT_RETRY_JITTER_FACTOR": {"test_value": 0.5},
    "PREFECT_CLI_COLORS": {"test_value": True},
    "PREFECT_CLI_PROMPT": {"test_value": True},
    "PREFECT_CLI_WRAP_LINES": {"test_value": True},
    "PREFECT_CLOUD_API_URL": {"test_value": "https://cloud.prefect.io"},
    "PREFECT_CLOUD_ENABLE_ORCHESTRATION_TELEMETRY": {"test_value": True},
    "PREFECT_CLOUD_MAX_LOG_SIZE": {"test_value": 25_000},
    "PREFECT_CLOUD_UI_URL": {"test_value": "https://cloud.prefect.io"},
    "PREFECT_DEBUG_MODE": {"test_value": True},
    "PREFECT_DEFAULT_DOCKER_BUILD_NAMESPACE": {"test_value": "prefect", "legacy": True},
    "PREFECT_DEFAULT_RESULT_STORAGE_BLOCK": {"test_value": "block", "legacy": True},
    "PREFECT_DEFAULT_WORK_POOL_NAME": {"test_value": "default", "legacy": True},
    "PREFECT_DEPLOYMENT_CONCURRENCY_SLOT_WAIT_SECONDS": {
        "test_value": 10.0,
        "legacy": True,
    },
    "PREFECT_DEPLOYMENT_SCHEDULE_MAX_SCHEDULED_RUNS": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_DEPLOYMENTS_CLEAR_SCHEDULES_ON_EMPTY": {"test_value": True},
    "PREFECT_DEPLOYMENTS_DEFAULT_DOCKER_BUILD_NAMESPACE": {"test_value": "prefect"},
    "PREFECT_DEPLOYMENTS_DEFAULT_WORK_POOL_NAME": {"test_value": "default"},
    "PREFECT_EVENTS_EXPIRED_BUCKET_BUFFER": {
        "test_value": timedelta(seconds=60),
        "legacy": True,
    },
    "PREFECT_EVENTS_MAXIMUM_LABELS_PER_RESOURCE": {"test_value": 10, "legacy": True},
    "PREFECT_EVENTS_MAXIMUM_RELATED_RESOURCES": {"test_value": 10, "legacy": True},
    "PREFECT_EVENTS_MAXIMUM_SIZE_BYTES": {"test_value": 10, "legacy": True},
    "PREFECT_EVENTS_MAXIMUM_WEBSOCKET_BACKFILL": {
        "test_value": timedelta(minutes=15),
        "legacy": True,
    },
    "PREFECT_EVENTS_PROACTIVE_GRANULARITY": {
        "test_value": timedelta(seconds=5),
        "legacy": True,
    },
    "PREFECT_EVENTS_RETENTION_PERIOD": {
        "test_value": timedelta(hours=7),
        "legacy": True,
    },
    "PREFECT_EVENTS_WEBSOCKET_BACKFILL_PAGE_SIZE": {"test_value": 10, "legacy": True},
    "PREFECT_EVENTS_WORKER_MAX_QUEUE_SIZE": {"test_value": 5000},
    "PREFECT_EXPERIMENTAL_WARN": {"test_value": True, "legacy": True},
    "PREFECT_EXPERIMENTS_WARN": {"test_value": True},
    "PREFECT_EXPERIMENTS_AGGREGATE_NESTED_STATES": {"test_value": True},
    "PREFECT_EXPERIMENTS_PLUGINS_ALLOW": {
        "test_value": "plugin1,plugin2",
        "expected_value": {"plugin1", "plugin2"},
        "legacy": True,
    },
    "PREFECT_EXPERIMENTS_PLUGINS_DENY": {
        "test_value": "plugin3",
        "expected_value": {"plugin3"},
        "legacy": True,
    },
    "PREFECT_EXPERIMENTS_PLUGINS_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_EXPERIMENTS_PLUGINS_SAFE_MODE": {"test_value": True, "legacy": True},
    "PREFECT_EXPERIMENTS_PLUGINS_SETUP_TIMEOUT_SECONDS": {
        "test_value": 30.0,
        "legacy": True,
    },
    "PREFECT_EXPERIMENTS_PLUGINS_STRICT": {"test_value": True, "legacy": True},
    "PREFECT_PLUGINS_ALLOW": {
        "test_value": "plugin1,plugin2",
        "expected_value": {"plugin1", "plugin2"},
    },
    "PREFECT_PLUGINS_DENY": {
        "test_value": "plugin3",
        "expected_value": {"plugin3"},
    },
    "PREFECT_PLUGINS_ENABLED": {"test_value": True},
    "PREFECT_PLUGINS_SAFE_MODE": {"test_value": True},
    "PREFECT_PLUGINS_SETUP_TIMEOUT_SECONDS": {"test_value": 30.0},
    "PREFECT_PLUGINS_STRICT": {"test_value": True},
    "PREFECT_FLOW_DEFAULT_RETRIES": {"test_value": 10, "legacy": True},
    "PREFECT_FLOWS_DEFAULT_RETRIES": {"test_value": 10},
    "PREFECT_FLOW_DEFAULT_RETRY_DELAY_SECONDS": {"test_value": 10, "legacy": True},
    "PREFECT_FLOWS_DEFAULT_RETRY_DELAY_SECONDS": {"test_value": 10},
    "PREFECT_HOME": {"test_value": Path.home() / ".prefect" / "test"},
    "PREFECT_INTERNAL_LOGGING_LEVEL": {"test_value": "INFO"},
    "PREFECT_LOCAL_STORAGE_PATH": {
        "test_value": Path("/path/to/storage"),
        "legacy": True,
    },
    "PREFECT_LOGGING_COLORS": {"test_value": True},
    "PREFECT_LOGGING_CONFIG_PATH": {"test_value": Path("/path/to/settings.yaml")},
    "PREFECT_LOGGING_EXTRA_LOGGERS": {"test_value": ["foo", "bar"]},
    "PREFECT_LOGGING_INTERNAL_LEVEL": {"test_value": "INFO", "legacy": True},
    "PREFECT_LOGGING_LEVEL": {"test_value": "INFO"},
    "PREFECT_LOGGING_LOG_PRINTS": {"test_value": True},
    "PREFECT_LOGGING_MARKUP": {"test_value": True},
    "PREFECT_LOGGING_SERVER_LEVEL": {"test_value": "INFO", "legacy": True},
    "PREFECT_LOGGING_SETTINGS_PATH": {
        "test_value": Path("/path/to/settings.toml"),
        "legacy": True,
    },
    "PREFECT_LOGGING_TO_API_BATCH_INTERVAL": {"test_value": 10.0},
    "PREFECT_LOGGING_TO_API_BATCH_SIZE": {"test_value": 5_000_000},
    "PREFECT_LOGGING_TO_API_ENABLED": {"test_value": True},
    "PREFECT_LOGGING_TO_API_MAX_LOG_SIZE": {"test_value": 10},
    "PREFECT_LOGGING_TO_API_WHEN_MISSING_FLOW": {"test_value": "ignore"},
    "PREFECT_MEMOIZE_BLOCK_AUTO_REGISTRATION": {"test_value": True, "legacy": True},
    "PREFECT_MEMO_STORE_PATH": {"test_value": Path("/path/to/memo"), "legacy": True},
    "PREFECT_MESSAGING_BROKER": {"test_value": "broker", "legacy": True},
    "PREFECT_MESSAGING_CACHE": {"test_value": "cache", "legacy": True},
    "PREFECT_PROFILES_PATH": {"test_value": Path("/path/to/profiles.toml")},
    "PREFECT_RESULTS_DEFAULT_SERIALIZER": {"test_value": "serializer"},
    "PREFECT_RESULTS_DEFAULT_STORAGE_BLOCK": {"test_value": "block"},
    "PREFECT_RESULTS_LOCAL_STORAGE_PATH": {"test_value": Path("/path/to/storage")},
    "PREFECT_RESULTS_PERSIST_BY_DEFAULT": {"test_value": True},
    "PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES": {"test_value": True},
    "PREFECT_RUNNER_CRASH_ON_CANCELLATION_FAILURE": {"test_value": True},
    "PREFECT_FLOWS_HEARTBEAT_FREQUENCY": {"test_value": 30},
    "PREFECT_RUNNER_HEARTBEAT_FREQUENCY": {"test_value": 30, "legacy": True},
    "PREFECT_RUNNER_POLL_FREQUENCY": {"test_value": 10},
    "PREFECT_RUNNER_PROCESS_LIMIT": {"test_value": 10},
    "PREFECT_RUNNER_SERVER_ENABLE": {"test_value": True},
    "PREFECT_RUNNER_SERVER_HOST": {"test_value": "host"},
    "PREFECT_RUNNER_SERVER_LOG_LEVEL": {"test_value": "INFO"},
    "PREFECT_RUNNER_SERVER_MISSED_POLLS_TOLERANCE": {"test_value": 10},
    "PREFECT_RUNNER_SERVER_PORT": {"test_value": 8080},
    "PREFECT_SERVER_ALLOW_EPHEMERAL_MODE": {"test_value": True, "legacy": True},
    "PREFECT_SERVER_API_AUTH_STRING": {"test_value": "admin:admin"},
    "PREFECT_SERVER_API_BASE_PATH": {"test_value": "/v2/api"},
    "PREFECT_SERVER_ANALYTICS_ENABLED": {"test_value": True},
    "PREFECT_SERVER_API_CORS_ALLOWED_HEADERS": {"test_value": "foo"},
    "PREFECT_SERVER_API_CORS_ALLOWED_METHODS": {"test_value": "foo"},
    "PREFECT_SERVER_API_CORS_ALLOWED_ORIGINS": {"test_value": "foo"},
    "PREFECT_SERVER_API_CSRF_TOKEN_EXPIRATION": {"test_value": timedelta(seconds=10)},
    "PREFECT_SERVER_API_CSRF_PROTECTION_ENABLED": {"test_value": True},
    "PREFECT_SERVER_API_DEFAULT_LIMIT": {"test_value": 10},
    "PREFECT_SERVER_API_HOST": {"test_value": "host"},
    "PREFECT_SERVER_API_MAX_PARAMETER_SIZE": {"test_value": 1024},
    "PREFECT_SERVER_API_KEEPALIVE_TIMEOUT": {"test_value": 10},
    "PREFECT_SERVER_API_PORT": {"test_value": 4200},
    "PREFECT_SERVER_API_WEBSOCKET_PING_INTERVAL": {"test_value": 30.0},
    "PREFECT_SERVER_API_WEBSOCKET_PING_TIMEOUT": {"test_value": 30.0},
    "PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE": {
        "test_value": "prefect.server.concurrency.lease_storage.filesystem"
    },
    "PREFECT_SERVER_CONCURRENCY_INITIAL_DEPLOYMENT_LEASE_DURATION": {
        "test_value": 120.0
    },
    "PREFECT_SERVER_CONCURRENCY_MAXIMUM_CONCURRENCY_SLOT_WAIT_SECONDS": {
        "test_value": 60.0
    },
    "PREFECT_SERVER_CORS_ALLOWED_HEADERS": {"test_value": "foo", "legacy": True},
    "PREFECT_SERVER_CORS_ALLOWED_METHODS": {"test_value": "foo", "legacy": True},
    "PREFECT_SERVER_CORS_ALLOWED_ORIGINS": {"test_value": "foo", "legacy": True},
    "PREFECT_SERVER_CSRF_PROTECTION_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_SERVER_CSRF_TOKEN_EXPIRATION": {
        "test_value": timedelta(seconds=10),
        "legacy": True,
    },
    "PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT": {"test_value": 10.0},
    "PREFECT_SERVER_DATABASE_CONNECTION_URL": {"test_value": "sqlite:///"},
    "PREFECT_SERVER_DATABASE_DRIVER": {"test_value": "sqlite+aiosqlite"},
    "PREFECT_SERVER_DATABASE_ECHO": {"test_value": True},
    "PREFECT_SERVER_DATABASE_HOST": {"test_value": "localhost"},
    "PREFECT_SERVER_DATABASE_MIGRATE_ON_START": {"test_value": True},
    "PREFECT_SERVER_DATABASE_MIGRATION_TIMEOUT": {"test_value": 10.0},
    "PREFECT_SERVER_DATABASE_NAME": {"test_value": "prefect"},
    "PREFECT_SERVER_DATABASE_PASSWORD": {"test_value": "password"},
    "PREFECT_SERVER_DATABASE_PORT": {"test_value": 5432},
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_APPLICATION_NAME": {
        "test_value": "prefect"
    },
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_PREPARED_STATEMENT_CACHE_SIZE": {
        "test_value": 1
    },
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_SEARCH_PATH": {
        "test_value": "myschema"
    },
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_STATEMENT_CACHE_SIZE": {
        "test_value": 1
    },
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_TLS_CA_FILE": {"test_value": ""},
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_TLS_KEY_FILE": {"test_value": ""},
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_TLS_CERT_FILE": {"test_value": ""},
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_TLS_ENABLED": {
        "test_value": False
    },
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_TLS_CHECK_HOSTNAME": {
        "test_value": True
    },
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_MAX_OVERFLOW": {"test_value": 10},
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_POOL_RECYCLE": {"test_value": 10},
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_POOL_SIZE": {"test_value": 10},
    "PREFECT_SERVER_DATABASE_SQLALCHEMY_POOL_TIMEOUT": {"test_value": 10.0},
    "PREFECT_SERVER_DATABASE_TIMEOUT": {"test_value": 10.0},
    "PREFECT_SERVER_DATABASE_USER": {"test_value": "user"},
    "PREFECT_SERVER_DEPLOYMENTS_CONCURRENCY_SLOT_WAIT_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_DEPLOYMENT_SCHEDULE_MAX_SCHEDULED_RUNS": {"test_value": 10},
    "PREFECT_SERVER_DOCKET_NAME": {"test_value": "test-docket"},
    "PREFECT_SERVER_DOCKET_URL": {"test_value": "redis://localhost:6379/0"},
    "PREFECT_SERVER_WORKER_CHANNEL_CLEANUP_COMPLETED_IDEMPOTENCY_RETENTION_SECONDS": {
        "test_value": 3600.0
    },
    "PREFECT_SERVER_WORKER_CHANNEL_CLEANUP_LEASE_SECONDS": {"test_value": 60.0},
    "PREFECT_SERVER_WORKER_CHANNEL_CLEANUP_MAX_DELIVERY_ATTEMPTS": {"test_value": 5},
    "PREFECT_SERVER_WORKER_CHANNEL_CLEANUP_QUEUE_STORAGE": {
        "test_value": "prefect.server.worker_communication.cleanup_queue.memory"
    },
    "PREFECT_SERVER_EPHEMERAL_ENABLED": {"test_value": True},
    "PREFECT_SERVER_EPHEMERAL_STARTUP_TIMEOUT_SECONDS": {"test_value": 10},
    "PREFECT_SERVER_EVENTS_CAUSAL_ORDERING": {
        "test_value": "prefect.server.events.ordering.memory"
    },
    "PREFECT_SERVER_EVENTS_EXPIRED_BUCKET_BUFFER": {
        "test_value": timedelta(seconds=60)
    },
    "PREFECT_SERVER_EVENTS_MAXIMUM_EVENT_NAME_LENGTH": {"test_value": 1024},
    "PREFECT_SERVER_EVENTS_MAXIMUM_LABELS_PER_RESOURCE": {"test_value": 10},
    "PREFECT_SERVER_EVENTS_MAXIMUM_RELATED_RESOURCES": {"test_value": 10},
    "PREFECT_SERVER_EVENTS_MAXIMUM_SIZE_BYTES": {"test_value": 10},
    "PREFECT_SERVER_EVENTS_MAXIMUM_WEBSOCKET_BACKFILL": {
        "test_value": timedelta(minutes=15)
    },
    "PREFECT_SERVER_EVENTS_MESSAGING_BROKER": {"test_value": "broker"},
    "PREFECT_SERVER_EVENTS_MESSAGING_CACHE": {"test_value": "cache"},
    "PREFECT_SERVER_EVENTS_PROACTIVE_GRANULARITY": {"test_value": timedelta(seconds=5)},
    "PREFECT_SERVER_EVENTS_RELATED_RESOURCE_CACHE_TTL": {
        "test_value": timedelta(seconds=10)
    },
    "PREFECT_SERVER_EVENTS_RETENTION_PERIOD": {"test_value": timedelta(hours=7)},
    "PREFECT_SERVER_EVENTS_STREAM_OUT_ENABLED": {"test_value": True},
    "PREFECT_SERVER_EVENTS_WEBSOCKET_BACKFILL_PAGE_SIZE": {"test_value": 250},
    "PREFECT_SERVER_FLOW_RUN_GRAPH_MAX_ARTIFACTS": {"test_value": 10},
    "PREFECT_SERVER_FLOW_RUN_GRAPH_MAX_NODES": {"test_value": 100},
    "PREFECT_SERVER_LOGGING_LEVEL": {"test_value": "INFO"},
    "PREFECT_SERVER_LOG_RETRYABLE_ERRORS": {"test_value": True},
    "PREFECT_SERVER_LOGS_STREAM_OUT_ENABLED": {"test_value": True},
    "PREFECT_SERVER_LOGS_STREAM_PUBLISHING_ENABLED": {"test_value": True},
    "PREFECT_SERVER_MEMO_STORE_PATH": {"test_value": Path("/path/to/memo")},
    "PREFECT_SERVER_MEMOIZE_BLOCK_AUTO_REGISTRATION": {"test_value": True},
    "PREFECT_SERVER_METRICS_ENABLED": {"test_value": True},
    "PREFECT_SERVER_REGISTER_BLOCKS_ON_START": {"test_value": True},
    "PREFECT_SERVER_SERVICES_CANCELLATION_CLEANUP_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_CANCELLATION_CLEANUP_CANCELLING_TIMEOUT_SECONDS": {
        "test_value": 60.0
    },
    "PREFECT_SERVER_SERVICES_CANCELLATION_CLEANUP_LOOP_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_DB_VACUUM_BATCH_SIZE": {"test_value": 500},
    "PREFECT_SERVER_SERVICES_DB_VACUUM_ENABLED": {
        "test_value": "events,flow_runs",
        "expected_value": {"events", "flow_runs"},
    },
    "PREFECT_SERVER_SERVICES_DB_VACUUM_EVENT_RETENTION_OVERRIDES": {
        "test_value": '{"prefect.flow-run.heartbeat": 3600}',
        "expected_value": {"prefect.flow-run.heartbeat": timedelta(hours=1)},
    },
    "PREFECT_SERVER_SERVICES_DB_VACUUM_LOOP_SECONDS": {"test_value": 1800.0},
    "PREFECT_SERVER_SERVICES_DB_VACUUM_ORPHAN_CLEANUP_LOOP_SECONDS": {
        "test_value": 43200.0
    },
    "PREFECT_SERVER_SERVICES_DB_VACUUM_RETENTION_PERIOD": {
        "test_value": 172800,
        "expected_value": timedelta(days=2),
    },
    "PREFECT_SERVER_SERVICES_EVENT_LOGGER_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_EVENT_PERSISTER_BATCH_SIZE": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_EVENT_PERSISTER_READ_BATCH_SIZE": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_EVENT_PERSISTER_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_EVENT_PERSISTER_FLUSH_INTERVAL": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_EVENT_PERSISTER_MAX_FLUSH_RETRIES": {"test_value": 3},
    "PREFECT_SERVER_SERVICES_EVENT_PERSISTER_QUEUE_MAX_SIZE": {"test_value": 10000},
    "PREFECT_SERVER_SERVICES_FOREMAN_DEPLOYMENT_LAST_POLLED_TIMEOUT_SECONDS": {
        "test_value": 10
    },
    "PREFECT_SERVER_SERVICES_FOREMAN_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_FOREMAN_FALLBACK_HEARTBEAT_INTERVAL_SECONDS": {
        "test_value": 10
    },
    "PREFECT_SERVER_SERVICES_FOREMAN_INACTIVITY_HEARTBEAT_MULTIPLE": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_FOREMAN_LOOP_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_FOREMAN_WORK_QUEUE_LAST_POLLED_TIMEOUT_SECONDS": {
        "test_value": 10
    },
    "PREFECT_SERVER_SERVICES_LATE_RUNS_AFTER_SECONDS": {
        "test_value": timedelta(seconds=15)
    },
    "PREFECT_SERVER_SERVICES_LATE_RUNS_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_LATE_RUNS_LOOP_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_PAUSE_EXPIRATIONS_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_PAUSE_EXPIRATIONS_LOOP_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_REPOSSESSOR_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_REPOSSESSOR_LOOP_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_CLEANUP_RECONCILER_BATCH_SIZE": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_CLEANUP_RECONCILER_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_CLEANUP_RECONCILER_LOOP_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_SCHEDULER_DEPLOYMENT_BATCH_SIZE": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_SCHEDULER_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_SCHEDULER_INSERT_BATCH_SIZE": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_SCHEDULER_LOOP_SECONDS": {"test_value": 10.0},
    "PREFECT_SERVER_SERVICES_SCHEDULER_MAX_RUNS": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_SCHEDULER_MAX_SCHEDULED_TIME": {
        "test_value": timedelta(hours=10)
    },
    "PREFECT_SERVER_SERVICES_SCHEDULER_RECENT_DEPLOYMENTS_LOOP_SECONDS": {
        "test_value": 5.0
    },
    "PREFECT_SERVER_SERVICES_SCHEDULER_MIN_RUNS": {"test_value": 10},
    "PREFECT_SERVER_SERVICES_SCHEDULER_MIN_SCHEDULED_TIME": {
        "test_value": timedelta(minutes=10)
    },
    "PREFECT_SERVER_SERVICES_TASK_RUN_RECORDER_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_TASK_RUN_RECORDER_BATCH_SIZE": {"test_value": 1},
    "PREFECT_SERVER_SERVICES_TASK_RUN_RECORDER_FLUSH_INTERVAL": {"test_value": 1.0},
    "PREFECT_SERVER_SERVICES_TASK_RUN_RECORDER_READ_BATCH_SIZE": {"test_value": 1},
    "PREFECT_SERVER_SERVICES_TRIGGERS_ENABLED": {"test_value": True},
    "PREFECT_SERVER_SERVICES_TRIGGERS_READ_BATCH_SIZE": {"test_value": 1},
    "PREFECT_SERVER_SERVICES_TRIGGERS_PG_NOTIFY_HEARTBEAT_INTERVAL_SECONDS": {
        "test_value": 5
    },
    "PREFECT_SERVER_SERVICES_TRIGGERS_PG_NOTIFY_RECONNECT_INTERVAL_SECONDS": {
        "test_value": 10
    },
    "PREFECT_SERVER_TASKS_MAX_CACHE_KEY_LENGTH": {"test_value": 10},
    "PREFECT_SERVER_TASKS_SCHEDULING_MAX_RETRY_QUEUE_SIZE": {"test_value": 10},
    "PREFECT_SERVER_TASKS_SCHEDULING_MAX_SCHEDULED_QUEUE_SIZE": {"test_value": 10},
    "PREFECT_SERVER_TASKS_SCHEDULING_PENDING_TASK_TIMEOUT": {
        "test_value": timedelta(seconds=10),
    },
    "PREFECT_SERVER_TASKS_TAG_CONCURRENCY_SLOT_WAIT_SECONDS": {
        "test_value": 10.0,
    },
    "PREFECT_SERVER_UI_API_URL": {"test_value": "https://api.prefect.io"},
    "PREFECT_SERVER_UI_ENABLED": {"test_value": True},
    "PREFECT_SERVER_UI_SERVE_BASE": {"test_value": "/base"},
    "PREFECT_SERVER_UI_SHOW_PROMOTIONAL_CONTENT": {"test_value": False},
    "PREFECT_SERVER_UI_STATIC_DIRECTORY": {"test_value": "/path/to/static"},
    "PREFECT_SERVER_UI_V2_ENABLED": {"test_value": False},
    "PREFECT_SILENCE_API_URL_MISCONFIGURATION": {"test_value": True},
    "PREFECT_SQLALCHEMY_MAX_OVERFLOW": {"test_value": 10, "legacy": True},
    "PREFECT_SQLALCHEMY_POOL_SIZE": {"test_value": 10, "legacy": True},
    "PREFECT_TASKS_DEFAULT_NO_CACHE": {"test_value": True},
    "PREFECT_TASKS_DEFAULT_PERSIST_RESULT": {"test_value": True},
    "PREFECT_TASKS_DEFAULT_RETRIES": {"test_value": 10},
    "PREFECT_TASKS_DEFAULT_RETRY_DELAY_SECONDS": {"test_value": 10},
    "PREFECT_TASKS_DISABLE_CACHING": {"test_value": False},
    "PREFECT_TASKS_REFRESH_CACHE": {"test_value": True},
    "PREFECT_TASKS_RUNNER_PROCESS_POOL_MAX_WORKERS": {"test_value": 5},
    "PREFECT_TASKS_RUNNER_THREAD_POOL_MAX_WORKERS": {"test_value": 5},
    "PREFECT_TASKS_SCHEDULING_DEFAULT_STORAGE_BLOCK": {"test_value": "block"},
    "PREFECT_TASKS_SCHEDULING_DELETE_FAILED_SUBMISSIONS": {"test_value": True},
    "PREFECT_TASK_DEFAULT_RETRIES": {"test_value": 10, "legacy": True},
    "PREFECT_TASK_DEFAULT_RETRY_DELAY_SECONDS": {"test_value": 10, "legacy": True},
    "PREFECT_TASK_RUN_TAG_CONCURRENCY_SLOT_WAIT_SECONDS": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_TASK_SCHEDULING_DEFAULT_STORAGE_BLOCK": {
        "test_value": "block",
        "legacy": True,
    },
    "PREFECT_TASK_SCHEDULING_DELETE_FAILED_SUBMISSIONS": {
        "test_value": True,
        "legacy": True,
    },
    "PREFECT_TASK_SCHEDULING_MAX_RETRY_QUEUE_SIZE": {"test_value": 10, "legacy": True},
    "PREFECT_TASK_SCHEDULING_MAX_SCHEDULED_QUEUE_SIZE": {
        "test_value": 10,
        "legacy": True,
    },
    "PREFECT_TASK_SCHEDULING_PENDING_TASK_TIMEOUT": {
        "test_value": timedelta(seconds=10),
        "legacy": True,
    },
    "PREFECT_TELEMETRY_ENABLE_RESOURCE_METRICS": {"test_value": False},
    "PREFECT_TELEMETRY_RESOURCE_METRICS_INTERVAL_SECONDS": {"test_value": 30},
    "PREFECT_TESTING_TEST_MODE": {"test_value": True},
    "PREFECT_TESTING_TEST_SETTING": {"test_value": "bar"},
    "PREFECT_TESTING_UNIT_TEST_LOOP_DEBUG": {"test_value": True},
    "PREFECT_TESTING_UNIT_TEST_MODE": {"test_value": True},
    "PREFECT_TEST_MODE": {"test_value": True, "legacy": True},
    "PREFECT_TEST_SETTING": {"test_value": "bar", "legacy": True},
    "PREFECT_UI_API_URL": {"test_value": "https://api.prefect.io", "legacy": True},
    "PREFECT_UI_ENABLED": {"test_value": True, "legacy": True},
    "PREFECT_UI_SERVE_BASE": {"test_value": "/base", "legacy": True},
    "PREFECT_UI_STATIC_DIRECTORY": {"test_value": "/path/to/static", "legacy": True},
    "PREFECT_UI_URL": {"test_value": "https://ui.prefect.io"},
    "PREFECT_UNIT_TEST_LOOP_DEBUG": {"test_value": True, "legacy": True},
    "PREFECT_UNIT_TEST_MODE": {"test_value": True, "legacy": True},
    "PREFECT_WORKER_CANCELLATION_POLL_SECONDS": {"test_value": 60.0},
    "PREFECT_WORKER_DEBUG_MODE": {"test_value": True},
    "PREFECT_WORKER_ENABLE_CANCELLATION": {"test_value": True},
    "PREFECT_WORKER_HEARTBEAT_SECONDS": {"test_value": 10.0},
    "PREFECT_WORKER_PREFETCH_SECONDS": {"test_value": 10.0},
    "PREFECT_WORKER_QUERY_SECONDS": {"test_value": 10.0},
    "PREFECT_WORKER_WEBSERVER_HOST": {"test_value": "host"},
    "PREFECT_WORKER_WEBSERVER_PORT": {"test_value": 8080},
    "PREFECT_TASK_RUNNER_THREAD_POOL_MAX_WORKERS": {"test_value": 5, "legacy": True},
}


@pytest.fixture
def temporary_env_file(tmp_path: Path) -> Generator[Callable[[str], None], None, None]:
    with tmpchdir(str(tmp_path)):
        env_file = Path(".env")

        def _create_temp_env(content: str) -> None:
            env_file.write_text(content)

        yield _create_temp_env

        if env_file.exists():
            env_file.unlink()


@pytest.fixture
def temporary_toml_file(tmp_path: Path) -> Generator[Callable[[str], None], None, None]:
    with tmpchdir(str(tmp_path)):
        toml_file = Path("prefect.toml")

        def _create_temp_toml(content: str, path: Path = toml_file) -> None:
            nonlocal toml_file
            with path.open("w") as f:
                toml.dump(content, f)  # type: ignore
            toml_file = path  # update toml_file in case path was changed

        yield _create_temp_toml

        if toml_file.exists():
            toml_file.unlink()


class TestSettingClass:
    def test_setting_equality_with_value(self):
        with temporary_settings({PREFECT_TEST_SETTING: "foo"}):
            assert PREFECT_TEST_SETTING == "foo"
            assert PREFECT_TEST_SETTING != "bar"

    def test_setting_equality_with_self(self):
        assert PREFECT_TEST_SETTING == PREFECT_TEST_SETTING

    def test_setting_equality_with_other_setting(self):
        assert PREFECT_TEST_SETTING != PREFECT_TEST_MODE

    def test_setting_hash_is_consistent(self):
        assert hash(PREFECT_TEST_SETTING) == hash(PREFECT_TEST_SETTING)

    def test_setting_hash_is_unique(self):
        assert hash(PREFECT_TEST_SETTING) != hash(PREFECT_LOGGING_LEVEL)

    def test_setting_hash_consistent_on_value_change(self):
        original = hash(PREFECT_TEST_SETTING)
        with temporary_settings({PREFECT_TEST_SETTING: "foo"}):
            assert hash(PREFECT_TEST_SETTING) == original

    def test_setting_hash_is_consistent_after_deepcopy(self):
        assert hash(PREFECT_TEST_SETTING) == hash(copy.deepcopy(PREFECT_TEST_SETTING))


class TestSettingsClass:
    def test_settings_copy_with_update_does_not_mark_unset_as_set(self):
        settings = get_current_settings()
        set_keys = set(settings.model_dump(exclude_unset=True).keys())
        new_settings = settings.copy_with_update()
        new_set_keys = set(new_settings.model_dump(exclude_unset=True).keys())
        assert new_set_keys == set_keys

        new_settings = settings.copy_with_update(updates={PREFECT_TEST_SETTING: "TEST"})
        new_set_keys = set(new_settings.model_dump(exclude_unset=True).keys())
        assert new_set_keys == set_keys

        set_testing_keys = set(settings.testing.model_dump(exclude_unset=True).keys())
        new_set_testing_keys = set(
            new_settings.testing.model_dump(exclude_unset=True).keys()
        )
        assert new_set_testing_keys - set_testing_keys == {"test_setting"}

    def test_settings_copy_with_update(self):
        settings = get_current_settings()
        assert settings.testing.unit_test_mode is True

        with temporary_settings(restore_defaults={PREFECT_API_KEY}):
            new_settings = settings.copy_with_update(
                updates={PREFECT_CLIENT_RETRY_EXTRA_CODES: "400,500"},
                set_defaults={PREFECT_UNIT_TEST_MODE: False, PREFECT_API_KEY: "TEST"},
            )
            assert new_settings.testing.unit_test_mode is True, (
                "Not changed, existing value was not default"
            )
            assert (
                new_settings.api.key is not None
                and new_settings.api.key.get_secret_value() == "TEST"
            ), "Changed, existing value was default"
            assert new_settings.client.retry_extra_codes == {400, 500}

    def test_settings_copy_with_update_restore_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("PREFECT_TESTING_TEST_SETTING", "Not the default")
        settings = Settings()
        assert settings.testing.test_setting == "Not the default"
        new_settings = settings.copy_with_update(
            restore_defaults={PREFECT_TEST_SETTING},
        )
        assert new_settings.testing.test_setting == "FOO"

    def test_settings_loads_environment_variables_at_instantiation(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        assert PREFECT_TEST_MODE.value() is True

        monkeypatch.setenv("PREFECT_TESTING_TEST_MODE", "0")
        new_settings = Settings()
        assert PREFECT_TEST_MODE.value_from(new_settings) is False

    @pytest.mark.usefixtures("disable_hosted_api_server")
    def test_settings_to_environment_includes_all_settings_with_non_null_values(self):
        settings = get_current_settings()
        expected_names = {
            s.name
            for s in _get_settings_fields(Settings).values()
            if s.value() is not None
        }
        for name, metadata in SUPPORTED_SETTINGS.items():
            if metadata.get("legacy") and name in expected_names:
                expected_names.remove(name)
        assert set(settings.to_environment_variables().keys()) == expected_names

    def test_settings_to_environment_works_with_exclude_unset(self):
        valid_setting_names = _get_valid_setting_names(Settings)
        assert Settings(
            server=ServerSettings(api=ServerAPISettings(port=3000))
        ).to_environment_variables(exclude_unset=True) == {
            # From env. `PREFECT_`-prefixed variables that are not settings, such
            # as `PREFECT_LOGFIRE_ENABLED`, do not appear in the environment of a
            # `Settings` instance.
            **{
                var: os.environ[var] for var in os.environ if var in valid_setting_names
            },
            # From test settings
            "PREFECT_SERVER_LOGGING_LEVEL": "DEBUG",
            "PREFECT_TESTING_TEST_MODE": "True",
            "PREFECT_TESTING_UNIT_TEST_MODE": "True",
            # From init
            "PREFECT_SERVER_API_PORT": "3000",
        }

    def test_settings_to_environment_casts_to_strings(self):
        assert (
            Settings(
                server=ServerSettings(api=ServerAPISettings(port=3000))
            ).to_environment_variables()["PREFECT_SERVER_API_PORT"]
            == "3000"
        )
        assert (
            Settings(
                logging=LoggingSettings(extra_loggers="foo")
            ).to_environment_variables()["PREFECT_LOGGING_EXTRA_LOGGERS"]
            == "foo"
        )
        assert Settings(
            logging=LoggingSettings(extra_loggers=["foo", "bar"])
        ).to_environment_variables()["PREFECT_LOGGING_EXTRA_LOGGERS"] in (
            "foo,bar",
            "bar,foo",
        )
        assert (
            Settings(
                client=ClientSettings(retry_extra_codes=300)
            ).to_environment_variables()["PREFECT_CLIENT_RETRY_EXTRA_CODES"]
            == "300"
        )
        assert Settings(
            client=ClientSettings(retry_extra_codes={300, 400})
        ).to_environment_variables()["PREFECT_CLIENT_RETRY_EXTRA_CODES"] in (
            "300,400",
            "400,300",
        )

    @pytest.mark.parametrize("exclude_unset", [True, False])
    def test_settings_to_environment_roundtrip(
        self,
        exclude_unset: bool,
        monkeypatch: pytest.MonkeyPatch,
    ):
        settings = Settings()
        variables = settings.to_environment_variables(exclude_unset=exclude_unset)
        for key, value in variables.items():
            monkeypatch.setenv(key, value)
        new_settings = Settings()
        assert settings.model_dump() == new_settings.model_dump()

    @pytest.mark.parametrize(
        "settings,alias,expected",
        [
            (
                Settings(server=ServerSettings(logging_level="DEBUG")),
                "PREFECT_LOGGING_SERVER_LEVEL",
                "DEBUG",
            ),
            (
                Settings(results=ResultsSettings(default_storage_block="foo/bar")),
                "PREFECT_DEFAULT_RESULT_STORAGE_BLOCK",
                "foo/bar",
            ),
        ],
    )
    def test_settings_to_environment_includes_aliases(
        self, settings: Settings, alias: str, expected: str
    ):
        assert (
            settings.to_environment_variables(include_aliases=True).get(alias)
            == expected
        )

    @pytest.mark.parametrize(
        "alias",
        ["PREFECT_LOGGING_SERVER_LEVEL", "PREFECT_DEFAULT_RESULT_STORAGE_BLOCK"],
    )
    def test_settings_to_environment_doesnt_include_aliases_by_default(
        self, alias: str
    ):
        assert (
            Settings().to_environment_variables(include_aliases=False).get(alias)
            is None
        )

    def test_settings_hash_key(self):
        settings = Settings(testing=dict(test_mode=True))  # type: ignore
        diff_settings = Settings(testing=dict(test_mode=False))  # type: ignore

        assert settings.hash_key() == settings.hash_key()

        assert settings.hash_key() != diff_settings.hash_key()

    @pytest.mark.parametrize(
        "log_level_setting",
        [
            PREFECT_LOGGING_LEVEL,
            PREFECT_SERVER_LOGGING_LEVEL,
            PREFECT_LOGGING_SERVER_LEVEL,
        ],
    )
    def test_settings_validates_log_levels(
        self,
        log_level_setting: Setting,
        monkeypatch: pytest.MonkeyPatch,
    ):
        with pytest.raises(
            pydantic.ValidationError,
            match="should be 'DEBUG', 'INFO', 'WARNING', 'ERROR' or 'CRITICAL'",
        ):
            kwargs: dict[str, Any] = {}
            set_in_dict(kwargs, log_level_setting.accessor, "FOOBAR")
            Settings(**kwargs)

    @pytest.mark.parametrize(
        "log_level_setting",
        [
            PREFECT_LOGGING_LEVEL,
            PREFECT_SERVER_LOGGING_LEVEL,
        ],
    )
    def test_settings_uppercases_log_levels(
        self,
        log_level_setting: Setting,
    ):
        with temporary_settings({log_level_setting: "debug"}):
            assert log_level_setting.value() == "DEBUG"

    def test_equality_of_new_instances(self):
        assert Settings() == Settings()

    def test_equality_after_deep_copy(self):
        settings = Settings()
        assert copy.deepcopy(settings) == settings

    def test_equality_with_different_values(self):
        settings = Settings()
        assert (
            settings.copy_with_update(updates={PREFECT_TEST_SETTING: "foo"}) != settings
        )

    def test_include_secrets(self):
        settings = Settings(api=APISettings(key=pydantic.SecretStr("test")))

        assert get_from_dict(settings.model_dump(), "api.key") == pydantic.SecretStr(
            "test"
        )
        assert (
            get_from_dict(settings.model_dump(mode="json"), "api.key") == "**********"
        )
        assert (
            get_from_dict(
                settings.model_dump(context={"include_secrets": True}), "api.key"
            )
            == "test"
        )

    def test_loads_when_profile_path_does_not_exist(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(Path.home() / "nonexistent"))
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        assert Settings().testing.test_setting == "FOO"
        # Should default to ephemeral profile
        assert Settings().server.ephemeral.enabled

    def test_loads_when_profile_path_is_not_a_toml_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(tmp_path / "profiles.toml"))
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        with open(tmp_path / "profiles.toml", "w") as f:
            f.write("Ceci n'est pas un fichier toml")

        with pytest.warns(UserWarning, match="Failed to load profiles from"):
            assert Settings().testing.test_setting == "FOO"

    def test_read_toml_file_is_thread_safe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Regression test for concurrent access to the TTLCache in
        `_read_toml_file`. `TTLCache` is not thread-safe: `__setitem__` calls
        `expire()`, which walks the cache's internal linked list. Concurrent
        mutation corrupts that list and raises a spurious `KeyError` on a key
        that was just present (see OSS-8092).

        A near-zero TTL forces entries to expire on every access so `expire()`
        actually deletes links, and a tiny thread switch interval makes the GIL
        hand off inside those walks, which is what surfaces the race.
        """
        # replace the module-level cache with one that expires immediately so
        # every access exercises the expire()/mutate race
        monkeypatch.setattr(
            "prefect.settings.sources._file_cache",
            TTLCache(maxsize=100, ttl=0.0),
        )
        original_switch_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-9)

        paths: list[Path] = []
        for i in range(50):
            path = tmp_path / f"profiles_{i}.toml"
            path.write_text(f"[profiles.test]\nvalue = {i}\n")
            paths.append(path)

        def read_all() -> None:
            for _ in range(50):
                for path in paths:
                    _read_toml_file(path)

        try:
            with ThreadPoolExecutor(max_workers=16) as executor:
                futures = [executor.submit(read_all) for _ in range(16)]
                for future in futures:
                    future.result()
        finally:
            sys.setswitchinterval(original_switch_interval)

    def test_valid_setting_names_matches_supported_settings(self):
        assert set(_get_valid_setting_names(Settings)) == set(
            SUPPORTED_SETTINGS.keys()
        ), (
            "valid_setting_names output did not match supported settings. Please update SUPPORTED_SETTINGS if you are adding or removing a setting."
        )

    @pytest.mark.usefixtures("disable_hosted_api_server")
    def test_connected_to_cloud_true_when_api_url_matches_cloud(self):
        with temporary_settings(
            updates={PREFECT_API_URL: "https://api.prefect.cloud/api"}
        ) as settings:
            assert settings.connected_to_cloud is True

    @pytest.mark.usefixtures("disable_hosted_api_server")
    def test_connected_to_cloud_true_with_accounts_subdomain(self):
        with temporary_settings(
            updates={
                PREFECT_API_URL: "https://api.prefect.cloud/api/accounts/foo/workspaces/bar"
            }
        ) as settings:
            assert settings.connected_to_cloud is True

    @pytest.mark.usefixtures("disable_hosted_api_server")
    def test_connected_to_cloud_false_for_self_hosted(self):
        with temporary_settings(
            updates={PREFECT_API_URL: "http://localhost:4200/api"}
        ) as settings:
            assert settings.connected_to_cloud is False

    @pytest.mark.usefixtures("disable_hosted_api_server")
    def test_connected_to_cloud_false_when_no_api_url(self):
        with temporary_settings(restore_defaults={PREFECT_API_URL}) as settings:
            assert settings.connected_to_cloud is False

    @pytest.mark.usefixtures("disable_hosted_api_server")
    def test_connected_to_cloud_false_with_different_domain(self):
        with temporary_settings(
            updates={PREFECT_API_URL: "https://example.com/api"}
        ) as settings:
            assert settings.connected_to_cloud is False


class TestSettingAccess:
    def test_get_value_root_setting(self):
        with temporary_settings(
            updates={PREFECT_API_URL: "test"}
        ):  # Set a value so its not null
            assert PREFECT_API_URL.value() == "test"
            assert get_current_settings().api.url == "test"

    def test_get_value_nested_setting(self):
        value = prefect.settings.PREFECT_LOGGING_LEVEL.value()
        value_of = get_current_settings().logging.level
        value_from = PREFECT_LOGGING_LEVEL.value_from(get_current_settings())
        assert value == value_of == value_from

    def test_test_mode_access(self):
        assert PREFECT_TEST_MODE.value() is True

    def test_settings_in_truthy_statements_use_value(self):
        if PREFECT_TEST_MODE:
            assert True, "Treated as truth"
        else:
            assert False, "Not treated as truth"

        with temporary_settings(updates={PREFECT_TEST_MODE: False}):
            if not PREFECT_TEST_MODE:
                assert True, "Treated as truth"
            else:
                assert False, "Not treated as truth"

        # Test with a non-boolean setting

        if PREFECT_SERVER_API_HOST:
            assert True, "Treated as truth"
        else:
            assert False, "Not treated as truth"

        with temporary_settings(updates={PREFECT_SERVER_API_HOST: ""}):
            if not PREFECT_SERVER_API_HOST:
                assert True, "Treated as truth"
            else:
                assert False, "Not treated as truth"

    @pytest.mark.parametrize(
        "value,expected",
        [
            (None, []),
            ("foo", ["foo"]),
            ("foo,bar", ["foo", "bar"]),
            ("foo, bar, foobar ", ["foo", "bar", "foobar"]),
            (["foo", "bar"], ["foo", "bar"]),
        ],
        ids=[
            "none",
            "string",
            "comma_separated",
            "comma_separated_with_spaces",
            "python_list",
        ],
    )
    def test_extra_loggers(self, value: str | list[str], expected: list[str]):
        settings = Settings(logging=LoggingSettings(extra_loggers=value))
        assert set(PREFECT_LOGGING_EXTRA_LOGGERS.value_from(settings)) == set(expected)

    def test_prefect_home_expands_tilde_in_path(self):
        settings = Settings(home="~/test")  # type: ignore
        assert PREFECT_HOME.value_from(settings) == Path("~/test").expanduser()

    @pytest.mark.parametrize(
        "api_url,ui_url",
        [
            (None, None),
            (
                "https://api.prefect.cloud/api/accounts/ACCOUNT/workspaces/WORKSPACE",
                "https://app.prefect.cloud/account/ACCOUNT/workspace/WORKSPACE",
            ),
            ("http://my-orion/api", "http://my-orion"),
            ("https://api.foo.bar", "https://api.foo.bar"),
        ],
    )
    def test_ui_url_inferred_from_api_url(self, api_url: str, ui_url: str):
        with temporary_settings({PREFECT_API_URL: api_url}):
            assert PREFECT_UI_URL.value() == ui_url

    def test_ui_url_set_directly(self):
        with temporary_settings({PREFECT_UI_URL: "test"}):
            assert PREFECT_UI_URL.value() == "test"

    @pytest.mark.parametrize(
        "api_url,ui_url",
        [
            # We'll infer that app. and api. subdomains go together for prefect domains
            (
                "https://api.prefect.cloud/api",
                "https://app.prefect.cloud",
            ),
            (
                "https://api.theoretical.prefect.bonkers/api",
                "https://app.theoretical.prefect.bonkers",
            ),
            (
                "https://api.prefect.banooners/api",
                "https://app.prefect.banooners",
            ),
            # We'll leave URLs with non-prefect TLDs alone
            (
                "https://api.theoretical.prefect.customer.com/api",
                "https://api.theoretical.prefect.customer.com",
            ),
            # Some day, some day...
            (
                "https://api.prefect/api",
                "https://api.prefect",
            ),
            # We'll leave all other URLs alone
            ("http://prefect/api", "http://prefect"),
            ("http://my-cloud/api", "http://my-cloud"),
            ("https://api.foo.bar", "https://api.foo.bar"),
        ],
    )
    def test_cloud_ui_url_inferred_from_cloud_api_url(self, api_url: str, ui_url: str):
        with temporary_settings({PREFECT_CLOUD_API_URL: api_url}):
            assert PREFECT_CLOUD_UI_URL.value() == ui_url

    def test_cloud_ui_url_set_directly(self):
        with temporary_settings({PREFECT_CLOUD_UI_URL: "test"}):
            assert PREFECT_CLOUD_UI_URL.value() == "test"

    def test_ui_api_url_inferred_from_api_url(self):
        with temporary_settings({PREFECT_API_URL: "http://my-domain/api"}):
            assert PREFECT_UI_API_URL.value() == "http://my-domain/api"

    def test_ui_api_url_set_directly(self):
        with temporary_settings({PREFECT_UI_API_URL: "http://my-foo-domain/api"}):
            assert PREFECT_UI_API_URL.value() == "http://my-foo-domain/api"

    def test_ui_api_url_default(self):
        default_api_url = PREFECT_API_URL.value()
        assert PREFECT_UI_API_URL.value() == default_api_url

        assert default_api_url.startswith("http://localhost")
        assert default_api_url.endswith("/api")

    @pytest.mark.parametrize(
        "extra_codes,expected",
        [
            ("", set()),
            ("400", {400}),
            ("400,400,400", {400}),
            ("400,500", {400, 500}),
            ("400, 401, 402", {400, 401, 402}),
        ],
    )
    def test_client_retry_extra_codes(self, extra_codes: str, expected: set[int]):
        with temporary_settings({PREFECT_CLIENT_RETRY_EXTRA_CODES: extra_codes}):
            assert PREFECT_CLIENT_RETRY_EXTRA_CODES.value() == expected

    @pytest.mark.parametrize(
        "extra_codes",
        [
            "foo",
            "-1",
            "0",
            "10",
            "400,foo",
            "400,500,foo",
        ],
    )
    def test_client_retry_extra_codes_invalid(self, extra_codes: str):
        with pytest.raises(ValueError):
            with temporary_settings({PREFECT_CLIENT_RETRY_EXTRA_CODES: extra_codes}):
                PREFECT_CLIENT_RETRY_EXTRA_CODES.value()

    def test_default_task_retry_delay_seconds(self):
        sample_values_and_expected = (
            (None, None),
            ("", None),
            ("10", 10.0),
            ("10,20,30", [10.0, 20.0, 30.0]),
            ("10.0", 10.0),
            (10, 10.0),
            ([10, 20, 30], [10.0, 20.0, 30.0]),
        )
        for retry_delay_plaintext_value, expected in sample_values_and_expected:
            with temporary_settings(
                {PREFECT_TASK_DEFAULT_RETRY_DELAY_SECONDS: retry_delay_plaintext_value}
            ):
                assert PREFECT_TASK_DEFAULT_RETRY_DELAY_SECONDS.value() == expected

    def test_deprecated_ENV_VAR_attribute_access(self):
        settings = Settings()
        value = None
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")

            value = settings.PREFECT_TEST_MODE

            assert len(w) == 1
            assert issubclass(w[-1].category, DeprecationWarning)
            assert (
                "Accessing `Settings().PREFECT_TEST_MODE` is deprecated. Use `Settings().testing.test_mode` instead."
                in str(w[-1].message)
            )

        assert value == settings.testing.test_mode

    def test_settings_with_serialization_alias(self, monkeypatch: pytest.MonkeyPatch):
        assert not Settings().client.metrics.enabled
        # Use old value
        monkeypatch.setenv("PREFECT_CLIENT_ENABLE_METRICS", "True")
        assert Settings().client.metrics.enabled

        monkeypatch.delenv("PREFECT_CLIENT_ENABLE_METRICS", raising=False)
        assert not Settings().client.metrics.enabled

        # Use new value
        monkeypatch.setenv("PREFECT_CLIENT_METRICS_ENABLED", "True")
        assert Settings().client.metrics.enabled

        # Check both can be imported
        from prefect.settings import (
            PREFECT_CLIENT_ENABLE_METRICS,
            PREFECT_CLIENT_METRICS_ENABLED,
        )

        assert isinstance(PREFECT_CLIENT_ENABLE_METRICS, Setting)
        assert isinstance(PREFECT_CLIENT_METRICS_ENABLED, Setting)

    def test_heartbeat_frequency_legacy_env_var_alias(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that PREFECT_RUNNER_HEARTBEAT_FREQUENCY still works as an alias."""
        # Test with legacy env var
        monkeypatch.setenv("PREFECT_RUNNER_HEARTBEAT_FREQUENCY", "60")
        settings = Settings()
        assert settings.flows.heartbeat_frequency == 60

        # Cleanup and test with new env var
        monkeypatch.delenv("PREFECT_RUNNER_HEARTBEAT_FREQUENCY", raising=False)
        monkeypatch.setenv("PREFECT_FLOWS_HEARTBEAT_FREQUENCY", "90")
        settings = Settings()
        assert settings.flows.heartbeat_frequency == 90

    def test_db_vacuum_enabled_bool_true_compat(self, monkeypatch: pytest.MonkeyPatch):
        """Legacy ENABLED=true should retain automatic orphan cleanup."""
        monkeypatch.setenv("PREFECT_SERVER_SERVICES_DB_VACUUM_ENABLED", "true")
        settings = Settings()
        assert settings.server.services.db_vacuum.enabled_vacuum_types == {
            "events",
            "flow_runs",
            "orphans",
        }

    def test_db_vacuum_enabled_bool_false_compat(self, monkeypatch: pytest.MonkeyPatch):
        """Legacy ENABLED=false should preserve event vacuum (old default behavior)."""
        monkeypatch.setenv("PREFECT_SERVER_SERVICES_DB_VACUUM_ENABLED", "false")
        settings = Settings()
        assert settings.server.services.db_vacuum.enabled_vacuum_types == {"events"}

    def test_db_vacuum_enabled_rejects_invalid_types(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Invalid vacuum type names should raise a validation error."""
        monkeypatch.setenv("PREFECT_SERVER_SERVICES_DB_VACUUM_ENABLED", "events,bogus")
        settings = Settings()
        with pytest.raises(ValueError, match="Invalid vacuum type"):
            settings.server.services.db_vacuum.enabled_vacuum_types

    def test_db_vacuum_orphan_reconciliation_can_be_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv(
            "PREFECT_SERVER_SERVICES_DB_VACUUM_ENABLED", "events,orphans"
        )
        settings = Settings()
        assert settings.server.services.db_vacuum.enabled_vacuum_types == {
            "events",
            "orphans",
        }

    def test_db_vacuum_event_retention_override_rejects_negative(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Negative retention overrides should be rejected."""
        monkeypatch.setenv(
            "PREFECT_SERVER_SERVICES_DB_VACUUM_EVENT_RETENTION_OVERRIDES",
            '{"prefect.flow-run.heartbeat": -1}',
        )
        with pytest.raises(Exception, match="must be positive"):
            Settings()

    def test_deprecated_runner_heartbeat_frequency_access(self):
        """Test that accessing runner.heartbeat_frequency emits deprecation warning."""
        settings = get_current_settings()
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")

            # Access the deprecated attribute
            value = settings.runner.heartbeat_frequency

            assert len(w) == 1
            assert issubclass(w[-1].category, DeprecationWarning)
            assert "runner.heartbeat_frequency" in str(w[-1].message)
            assert "flows.heartbeat_frequency" in str(w[-1].message)

        # The value should equal the flows setting
        assert value == settings.flows.heartbeat_frequency


class TestDatabaseSettings:
    def test_migration_timeout_defaults_to_none(self):
        """Migrations are not bound by the application statement timeout.

        Schema changes such as concurrent index builds on large tables can take
        far longer than an ordinary API query, so `migration_timeout` defaults
        to no timeout rather than inheriting `server.database.timeout`.
        """
        settings = get_current_settings()
        assert settings.server.database.migration_timeout is None
        assert settings.server.database.timeout == 10.0

    @pytest.mark.parametrize("value", [0, -1.0])
    def test_migration_timeout_rejects_non_positive(self, value: float):
        """asyncpg's `command_timeout` requires a positive value, so a `0` or
        negative migration timeout must be rejected up front rather than failing
        every PostgreSQL migration connection at server startup.
        """
        with pytest.raises(pydantic.ValidationError):
            ServerDatabaseSettings(migration_timeout=value)

    def test_database_connection_url_templates_password(self):
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: (
                    "${PREFECT_API_DATABASE_PASSWORD}/test"
                ),
                PREFECT_API_DATABASE_PASSWORD: "password",
            }
        ):
            assert PREFECT_SERVER_DATABASE_CONNECTION_URL.value() == "password/test"

    def test_database_connection_url_raises_on_null_password(self):
        # Not exactly beautiful behavior here, but I think it's clear.
        # In the future, we may want to consider raising if attempting to template
        # a null value.
        with pytest.raises(ValueError, match="database password is None"):
            with temporary_settings(
                {
                    PREFECT_SERVER_DATABASE_CONNECTION_URL: (
                        "${PREFECT_API_DATABASE_PASSWORD}/test"
                    )
                }
            ):
                pass

    def test_warning_if_database_password_set_without_template_string(self):
        with pytest.warns(
            UserWarning,
            match=(
                "PREFECT_SERVER_DATABASE_PASSWORD is set but not included in the "
                "PREFECT_SERVER_DATABASE_CONNECTION_URL. "
                "The provided password will be ignored."
            ),
        ):
            with temporary_settings(
                {
                    PREFECT_SERVER_DATABASE_CONNECTION_URL: "test",
                    PREFECT_API_DATABASE_PASSWORD: "password",
                }
            ):
                pass

    def test_postgres_database_settings_may_be_set_individually(self):
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: None,
                PREFECT_API_DATABASE_DRIVER: "postgresql+asyncpg",
                PREFECT_API_DATABASE_HOST: "the-database-server.example.com",
                PREFECT_API_DATABASE_PORT: 15432,
                PREFECT_API_DATABASE_USER: "the-user",
                PREFECT_API_DATABASE_NAME: "the-database",
                PREFECT_API_DATABASE_PASSWORD: "the-password",
            }
        ):
            url = make_url(PREFECT_SERVER_DATABASE_CONNECTION_URL.value())
            assert url.drivername == "postgresql+asyncpg"
            assert url.host == "the-database-server.example.com"
            assert url.port == 15432
            assert url.username == "the-user"
            assert url.database == "the-database"
            assert url.password == "the-password"

    def test_postgres_connection_url_is_secret_when_parts_are_individually_set(self):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/16657
        """
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: None,
                PREFECT_API_DATABASE_DRIVER: "postgresql+asyncpg",
                PREFECT_API_DATABASE_HOST: "the-database-server.example.com",
                PREFECT_API_DATABASE_PORT: 15432,
                PREFECT_API_DATABASE_USER: "the-user",
                PREFECT_API_DATABASE_NAME: "the-database",
                PREFECT_API_DATABASE_PASSWORD: "the-password",
            }
        ):
            assert isinstance(
                get_current_settings().server.database.connection_url,
                pydantic.SecretStr,
            )

    def test_postgres_password_is_quoted(self):
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: None,
                PREFECT_API_DATABASE_DRIVER: "postgresql+asyncpg",
                PREFECT_API_DATABASE_HOST: "the-database-server.example.com",
                PREFECT_API_DATABASE_PORT: 15432,
                PREFECT_API_DATABASE_USER: "the-user",
                PREFECT_API_DATABASE_NAME: "the-database",
                PREFECT_API_DATABASE_PASSWORD: "the-password:has:funky!@stuff",
            }
        ):
            url = make_url(PREFECT_SERVER_DATABASE_CONNECTION_URL.value())
            assert url.drivername == "postgresql+asyncpg"
            assert url.host == "the-database-server.example.com"
            assert url.port == 15432
            assert url.username == "the-user"
            assert url.database == "the-database"
            assert url.password == "the-password:has:funky!@stuff"

    def test_postgres_database_settings_defaults_port(self):
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: None,
                PREFECT_API_DATABASE_DRIVER: "postgresql+asyncpg",
                PREFECT_API_DATABASE_HOST: "the-database-server.example.com",
                PREFECT_API_DATABASE_USER: "the-user",
                PREFECT_API_DATABASE_NAME: "the-database",
                PREFECT_API_DATABASE_PASSWORD: "the-password",
            }
        ):
            url = make_url(PREFECT_SERVER_DATABASE_CONNECTION_URL.value())
            assert url.drivername == "postgresql+asyncpg"
            assert url.host == "the-database-server.example.com"
            assert url.port == 5432
            assert url.username == "the-user"
            assert url.database == "the-database"
            assert url.password == "the-password"

    def test_sqlite_database_settings_may_be_set_individually(self):
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: None,
                PREFECT_API_DATABASE_DRIVER: "sqlite+aiosqlite",
                PREFECT_API_DATABASE_NAME: "/the/database/file/path.db",
            }
        ):
            url = make_url(PREFECT_SERVER_DATABASE_CONNECTION_URL.value())
            assert url.drivername == "sqlite+aiosqlite"
            assert url.database == "/the/database/file/path.db"

    def test_sqlite_database_driver_uses_default_path(self):
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: None,
                PREFECT_API_DATABASE_DRIVER: "sqlite+aiosqlite",
            }
        ):
            url = make_url(PREFECT_SERVER_DATABASE_CONNECTION_URL.value())
            assert url.drivername == "sqlite+aiosqlite"
            assert url.database == f"{PREFECT_HOME.value()}/prefect.db"

    def test_unknown_driver_raises(self):
        with pytest.raises(pydantic.ValidationError, match="literal_error"):
            with temporary_settings(
                {
                    PREFECT_SERVER_DATABASE_CONNECTION_URL: None,
                    PREFECT_API_DATABASE_DRIVER: "wat",
                }
            ):
                pass

    def test_connection_string_with_dollar_sign(self):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/11067.

        This test ensures that passwords with dollar signs do not cause issues when
        templating the connection string.
        """
        with temporary_settings(
            {
                PREFECT_SERVER_DATABASE_CONNECTION_URL: (
                    "postgresql+asyncpg://"
                    "the-user:the-$password@"
                    "the-database-server.example.com:5432"
                    "/the-database"
                ),
                PREFECT_API_DATABASE_USER: "the-user",
            }
        ):
            url = make_url(PREFECT_SERVER_DATABASE_CONNECTION_URL.value())
            assert url.drivername == "postgresql+asyncpg"
            assert url.host == "the-database-server.example.com"
            assert url.port == 5432
            assert url.username == "the-user"
            assert url.database == "the-database"
            assert url.password == "the-$password"

    def test_sqlalchemy_settings_migration(self):
        """Test that SQLAlchemy settings work with both old and new structures."""

        with pytest.warns(
            DeprecationWarning, match="moved to the `sqlalchemy` settings group."
        ):
            settings_with_old_keys = Settings(
                server=ServerSettings(
                    database=ServerDatabaseSettings(
                        sqlalchemy_pool_size=42,
                        sqlalchemy_max_overflow=37,
                    )
                )
            )
            assert settings_with_old_keys.server.database.sqlalchemy_pool_size == 42
            assert settings_with_old_keys.server.database.sqlalchemy_max_overflow == 37

        assert settings_with_old_keys.server.database.sqlalchemy.pool_size == 42
        assert settings_with_old_keys.server.database.sqlalchemy.max_overflow == 37

        settings_with_new_keys = Settings(
            server=ServerSettings(
                database=ServerDatabaseSettings(
                    sqlalchemy=SQLAlchemySettings(
                        pool_size=42,
                        max_overflow=37,
                    )
                )
            )
        )

        with pytest.warns(
            DeprecationWarning, match="moved to the `sqlalchemy` settings group."
        ):
            assert settings_with_new_keys.server.database.sqlalchemy_pool_size == 42
            assert settings_with_new_keys.server.database.sqlalchemy_max_overflow == 37

        # new keys are updated by setting new keys
        assert settings_with_new_keys.server.database.sqlalchemy.pool_size == 42
        assert settings_with_new_keys.server.database.sqlalchemy.max_overflow == 37

    def test_sqlalchemy_settings_migration_via_env_var(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("PREFECT_SERVER_DATABASE_SQLALCHEMY_POOL_SIZE", "128")
        monkeypatch.setenv("PREFECT_SERVER_DATABASE_SQLALCHEMY_MAX_OVERFLOW", "9001")
        assert Settings().server.database.sqlalchemy.pool_size == 128
        assert Settings().server.database.sqlalchemy.max_overflow == 9001

    def test_sqlalchemy_settings_migration_via_toml(
        self, temporary_toml_file: Callable[..., None]
    ):
        """Test that SQLAlchemy settings can be configured via TOML files."""
        toml_data: dict[str, Any] = {
            "server": {
                "database": {
                    "sqlalchemy": {
                        "pool_size": 42,
                        "max_overflow": 37,
                    }
                }
            }
        }
        temporary_toml_file(toml_data)

        settings = Settings()
        assert settings.server.database.sqlalchemy.pool_size == 42
        assert settings.server.database.sqlalchemy.max_overflow == 37

        with pytest.warns(
            DeprecationWarning, match="moved to the `sqlalchemy` settings group."
        ):
            assert settings.server.database.sqlalchemy_pool_size == 42
            assert settings.server.database.sqlalchemy_max_overflow == 37

    def test_search_path_setting_is_accessible(self, monkeypatch):
        """Test that the search_path setting can be set and accessed."""
        monkeypatch.setenv(
            "PREFECT_SERVER_DATABASE_SQLALCHEMY_CONNECT_ARGS_SEARCH_PATH", "myschema"
        )
        settings = Settings()
        assert (
            settings.server.database.sqlalchemy.connect_args.search_path == "myschema"
        )

    def test_search_path_setting_defaults_to_none(self):
        """Test that the search_path setting defaults to None."""
        settings = Settings()
        assert settings.server.database.sqlalchemy.connect_args.search_path is None


class TestTemporarySettings:
    def test_temporary_settings(self):
        assert PREFECT_TEST_MODE.value() is True
        with temporary_settings(updates={PREFECT_TEST_MODE: False}) as new_settings:
            assert PREFECT_TEST_MODE.value_from(new_settings) is False, (
                "Yields the new settings"
            )
            assert PREFECT_TEST_MODE.value() is False

        assert PREFECT_TEST_MODE.value() is True

    def test_temporary_settings_does_not_mark_unset_as_set(self):
        settings = get_current_settings()
        set_keys = set(settings.model_dump(exclude_unset=True).keys())
        with temporary_settings() as new_settings:
            pass
        new_set_keys = set(new_settings.model_dump(exclude_unset=True).keys())
        assert new_set_keys == set_keys

    def test_temporary_settings_can_restore_to_defaults_values(self):
        with temporary_settings(updates={PREFECT_API_DATABASE_PORT: 9001}):
            assert PREFECT_API_DATABASE_PORT.value() == 9001
            with temporary_settings(restore_defaults={PREFECT_API_DATABASE_PORT}):
                assert (
                    PREFECT_API_DATABASE_PORT.value()
                    == PREFECT_API_DATABASE_PORT.default()
                )

    def test_temporary_settings_accepts_setting_accessor_strings(self):
        assert get_current_settings().server.api.host == "127.0.0.1"

        with temporary_settings(updates={"server.api.host": "0.0.0.0"}) as settings:
            assert settings.server.api.host == "0.0.0.0"
            assert get_current_settings().server.api.host == "0.0.0.0"

        assert get_current_settings().server.api.host == "127.0.0.1"

    def test_temporary_settings_accepts_environment_variable_strings(self):
        with temporary_settings(updates={"PREFECT_SERVER_API_HOST": "0.0.0.0"}):
            assert get_current_settings().server.api.host == "0.0.0.0"

    def test_temporary_settings_set_defaults_accepts_setting_accessor_strings(self):
        with temporary_settings(set_defaults={"server.api.host": "0.0.0.0"}):
            assert get_current_settings().server.api.host == "0.0.0.0"

        with temporary_settings(updates={"server.api.host": "localhost"}):
            with temporary_settings(set_defaults={"server.api.host": "0.0.0.0"}):
                assert get_current_settings().server.api.host == "localhost"

    def test_temporary_settings_restore_defaults_accepts_setting_accessor_strings(self):
        with temporary_settings(updates={"server.api.host": "0.0.0.0"}):
            assert get_current_settings().server.api.host == "0.0.0.0"
            with temporary_settings(restore_defaults={"server.api.host"}):
                assert get_current_settings().server.api.host == "127.0.0.1"

    def test_temporary_settings_rejects_unknown_setting_strings(self):
        with pytest.raises(ValueError, match="Unknown setting"):
            with temporary_settings(updates={"server.api.not_real": "nope"}):
                pass

    def test_setting_accessor_type_alias_is_current(self):
        from typing import get_args

        from prefect.settings._types import SettingAccessor

        setting_keys = _get_settings_accessors(Settings)
        expected_accessors = set(setting_keys.values())

        assert set(get_args(SettingAccessor)) == expected_accessors

    def test_temporary_settings_restores_on_error(self):
        assert PREFECT_TEST_MODE.value() is True

        with pytest.raises(ValueError):
            with temporary_settings(updates={PREFECT_TEST_MODE: False}):
                raise ValueError()

        assert os.environ["PREFECT_TESTING_TEST_MODE"] == "1", (
            "Does not alter os environ."
        )
        assert PREFECT_TEST_MODE.value() is True


class TestSettingsSources:
    def test_env_source(self, temporary_env_file: Callable[[str], None]):
        temporary_env_file("PREFECT_CLIENT_RETRY_EXTRA_CODES=420,500")

        assert Settings().client.retry_extra_codes == {420, 500}

        os.unlink(".env")

        assert Settings().client.retry_extra_codes == set()

    def test_nested_setting_loaded_from_dotenv(
        self, temporary_env_file: Callable[[str], None]
    ):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/21664

        Pydantic-settings 2.14.0 added a new positional parameter to
        `DotEnvSettingsSource.__init__`. Passing arguments to `super().__init__`
        by position in `FilteredDotEnvSettingsSource` caused the `env_prefix`
        value to be interpreted as `case_sensitive`, breaking nested setting
        resolution from `.env` files (e.g. `PREFECT_API_URL` -> `api.url`).
        """
        temporary_env_file("PREFECT_API_URL=http://from-dotenv:4200/api")

        assert Settings().api.url == "http://from-dotenv:4200/api"

    def test_env_fifo_does_not_hang(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/21319"""
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.chdir(tmp_path)

        os.mkfifo(".env")

        from prefect.settings.sources import _get_profiles_path

        _get_profiles_path()

    @pytest.fixture
    def dotenv_opens(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """Records every open of a `.env` file, starting from an empty settings
        file cache."""
        monkeypatch.setattr(
            "prefect.settings.sources._file_cache", TTLCache(maxsize=100, ttl=60)
        )
        opened: list[str] = []
        original_open = builtins.open

        def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if str(file).endswith(".env"):
                opened.append(str(file))
            return original_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", counting_open)
        return opened

    def test_dotenv_file_read_once_across_settings_sources(
        self, temporary_env_file: Callable[[str], None], dotenv_opens: list[str]
    ):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/23532"""
        temporary_env_file("PREFECT_API_URL=http://from-dotenv:4200/api")

        assert Settings().api.url == "http://from-dotenv:4200/api"
        assert Settings().api.url == "http://from-dotenv:4200/api"

        assert len(dotenv_opens) == 1

    def test_dotenv_file_changes_are_reloaded(
        self, temporary_env_file: Callable[[str], None], dotenv_opens: list[str]
    ):
        temporary_env_file("PREFECT_CLIENT_RETRY_EXTRA_CODES=420")
        assert Settings().client.retry_extra_codes == {420}

        temporary_env_file("PREFECT_CLIENT_RETRY_EXTRA_CODES=420,500")
        assert Settings().client.retry_extra_codes == {420, 500}

        assert len(dotenv_opens) == 2

    @pytest.mark.skipif(
        Version(pydantic_settings.__version__) < Version("2.14"),
        reason="pydantic-settings < 2.14 does not read FIFO dotenv files",
    )
    def test_dotenv_fifo_read_once_across_settings_sources(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        dotenv_opens: list[str],
    ):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/23532

        1Password Environments mounts `.env` as a FIFO, where every open is
        served by 1Password, so it must only be read once.
        """
        monkeypatch.chdir(tmp_path)
        os.mkfifo(".env")
        stop = threading.Event()

        def serve() -> None:
            while not stop.is_set():
                fd = os.open(".env", os.O_WRONLY)
                try:
                    os.write(fd, b"PREFECT_API_URL=http://from-fifo:4200/api\n")
                except BrokenPipeError:
                    pass
                finally:
                    os.close(fd)

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        try:
            assert Settings().api.url == "http://from-fifo:4200/api"
            assert Settings().api.url == "http://from-fifo:4200/api"
        finally:
            stop.set()
            # unblock the server if it is waiting for a reader
            fd = os.open(".env", os.O_RDONLY | os.O_NONBLOCK)
            server.join(timeout=5)
            os.close(fd)

        assert len(dotenv_opens) == 1

    def test_dotenv_file_read_once_by_concurrent_settings_loads(
        self, temporary_env_file: Callable[[str], None], dotenv_opens: list[str]
    ):
        temporary_env_file("PREFECT_API_URL=http://from-dotenv:4200/api")
        barrier = threading.Barrier(8)

        def load() -> str | None:
            barrier.wait()
            return Settings().api.url

        with ThreadPoolExecutor(max_workers=8) as executor:
            urls = list(executor.map(lambda _: load(), range(8)))

        assert urls == ["http://from-dotenv:4200/api"] * 8
        assert len(dotenv_opens) == 1

    def test_dotenv_file_interpolation_uses_current_environment(
        self,
        monkeypatch: pytest.MonkeyPatch,
        temporary_env_file: Callable[[str], None],
        dotenv_opens: list[str],
    ):
        temporary_env_file("PREFECT_API_URL=${API_HOST}/api")

        monkeypatch.setenv("API_HOST", "http://host-a:4200")
        assert Settings().api.url == "http://host-a:4200/api"

        monkeypatch.setenv("API_HOST", "http://host-b:4200")
        assert Settings().api.url == "http://host-b:4200/api"

        assert len(dotenv_opens) == 1

    def test_env_file_can_be_overridden(
        self, temporary_env_file: Callable[[str], None]
    ):
        temporary_env_file("PREFECT_DOTENV_TEST_VALUE=from-dotenv")
        Path("custom.env").write_text("PREFECT_DOTENV_TEST_VALUE=from-custom")

        class DefaultEnvFileSettings(PrefectBaseSettings):
            model_config: ClassVar[SettingsConfigDict] = build_settings_config(
                ("dotenv_test",)
            )

            value: str = "default"

        class CustomEnvFileSettings(DefaultEnvFileSettings):
            model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
                env_file="custom.env"
            )

        class SubclassNoEnvFileSettings(DefaultEnvFileSettings):
            model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
                env_file=None
            )

        class NoEnvFileSettings(PrefectBaseSettings):
            model_config: ClassVar[SettingsConfigDict] = {
                **build_settings_config(("dotenv_test",)),
                "env_file": None,
            }

            value: str = "default"

        assert DefaultEnvFileSettings().value == "from-dotenv"
        assert CustomEnvFileSettings().value == "from-custom"
        assert SubclassNoEnvFileSettings().value == "default"
        assert NoEnvFileSettings().value == "default"

    def test_resolution_order(
        self,
        temporary_env_file: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        profiles_path = tmp_path / "profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))

        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_RETRY_EXTRA_CODES = "420,500"
                """
            )
        )

        assert Settings().client.retry_extra_codes == {420, 500}

        pyproject_toml_data = {
            "tool": {"prefect": {"client": {"retry_extra_codes": "200"}}}
        }
        with open("pyproject.toml", "w") as f:
            toml.dump(pyproject_toml_data, f)

        assert Settings().client.retry_extra_codes == {200}

        prefect_toml_data = {"client": {"retry_extra_codes": "300"}}
        with open("prefect.toml", "w") as f:
            toml.dump(prefect_toml_data, f)

        assert Settings().client.retry_extra_codes == {300}

        temporary_env_file("PREFECT_CLIENT_RETRY_EXTRA_CODES=429,500")

        assert Settings().client.retry_extra_codes == {429, 500}

        os.unlink(".env")

        assert Settings().client.retry_extra_codes == {300}

        os.unlink("prefect.toml")

        assert Settings().client.retry_extra_codes == {200}

        os.unlink("pyproject.toml")

        assert Settings().client.retry_extra_codes == {420, 500}

        monkeypatch.setenv("PREFECT_TEST_MODE", "1")
        monkeypatch.setenv("PREFECT_TESTING_UNIT_TEST_MODE", "1")
        monkeypatch.delenv("PREFECT_PROFILES_PATH", raising=True)

        assert Settings().client.retry_extra_codes == set()

    def test_read_legacy_setting_from_profile(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        Settings().client.metrics.enabled = False
        profiles_path = tmp_path / "profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))

        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_ENABLE_METRICS = "True"
                """
            )
        )

        assert Settings().client.metrics.enabled is True

    def test_resolution_order_with_nested_settings(
        self,
        temporary_env_file: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        profiles_path = tmp_path / "profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))

        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_API_URL = "http://example.com:4200"
                """
            )
        )

        assert Settings().api.url == "http://example.com:4200"

        temporary_env_file("PREFECT_API_URL=http://localhost:4200")

        assert Settings().api.url == "http://localhost:4200"

        os.unlink(".env")

        assert Settings().api.url == "http://example.com:4200"

    def test_profiles_path_from_env_source(
        self,
        temporary_env_file: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        profiles_path = tmp_path / "custom_profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_RETRY_EXTRA_CODES = "420,500"
                """
            )
        )

        temporary_env_file(f"PREFECT_PROFILES_PATH={profiles_path}")

        assert Settings().profiles_path == profiles_path
        assert Settings().client.retry_extra_codes == {420, 500}

        os.unlink(".env")

        monkeypatch.setenv("PREFECT_TEST_MODE", "1")
        monkeypatch.setenv("PREFECT_TESTING_UNIT_TEST_MODE", "1")

        assert Settings().client.retry_extra_codes == set()

    def test_profiles_path_from_toml_source(
        self,
        temporary_toml_file: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        profiles_path = tmp_path / "custom_profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_RETRY_EXTRA_CODES = "420,500"
                """
            )
        )

        temporary_toml_file({"profiles_path": str(profiles_path)})

        assert Settings().profiles_path == profiles_path
        assert Settings().client.retry_extra_codes == {420, 500}

        os.unlink("prefect.toml")

        monkeypatch.setenv("PREFECT_TEST_MODE", "1")
        monkeypatch.setenv("PREFECT_TESTING_UNIT_TEST_MODE", "1")

        assert Settings().client.retry_extra_codes == set()

    def test_profiles_path_from_pyproject_source(
        self,
        temporary_toml_file: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        profiles_path = tmp_path / "custom_profiles.toml"
        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_RETRY_EXTRA_CODES = "420,500"
                """
            )
        )

        temporary_toml_file(
            {"tool": {"prefect": {"profiles_path": str(profiles_path)}}},
            path=Path("pyproject.toml"),
        )

        assert Settings().profiles_path == profiles_path
        assert Settings().client.retry_extra_codes == {420, 500}

        os.unlink("pyproject.toml")

        monkeypatch.setenv("PREFECT_TEST_MODE", "1")
        monkeypatch.setenv("PREFECT_TESTING_UNIT_TEST_MODE", "1")

        assert Settings().client.retry_extra_codes == set()

    def test_profiles_path_resolution_order_from_sources(
        self,
        temporary_env_file: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        pyproject_profiles_path = tmp_path / "pyproject_profiles.toml"
        pyproject_profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_RETRY_EXTRA_CODES = "420,500"
                """
            )
        )

        toml_profiles_path = tmp_path / "toml_profiles.toml"
        toml_profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_RETRY_EXTRA_CODES = "300"
                """
            )
        )

        env_profiles_path = tmp_path / "env_profiles.toml"
        env_profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_CLIENT_RETRY_EXTRA_CODES = "200"
                """
            )
        )

        with open("pyproject.toml", "w") as f:
            toml.dump(
                {"tool": {"prefect": {"profiles_path": str(pyproject_profiles_path)}}},
                f,
            )

        assert Settings().profiles_path == pyproject_profiles_path
        assert Settings().client.retry_extra_codes == {420, 500}

        with open("prefect.toml", "w") as f:
            toml.dump({"profiles_path": str(toml_profiles_path)}, f)

        assert Settings().profiles_path == toml_profiles_path
        assert Settings().client.retry_extra_codes == {300}

        temporary_env_file(f"PREFECT_PROFILES_PATH={env_profiles_path}")

        assert Settings().profiles_path == env_profiles_path
        assert Settings().client.retry_extra_codes == {200}

        os.unlink(".env")

        assert Settings().profiles_path == toml_profiles_path
        assert Settings().client.retry_extra_codes == {300}

        os.unlink("prefect.toml")

        assert Settings().profiles_path == pyproject_profiles_path
        assert Settings().client.retry_extra_codes == {420, 500}

        os.unlink("pyproject.toml")

        monkeypatch.setenv("PREFECT_TEST_MODE", "1")
        monkeypatch.setenv("PREFECT_TESTING_UNIT_TEST_MODE", "1")

        assert Settings().client.retry_extra_codes == set()

    def test_dot_env_filters_as_expected(
        self,
        temporary_env_file: Callable[[str], None],
    ):
        expected_home = Settings().home
        expected_db_name = Settings().server.database.name
        temporary_env_file("HOME=foo\nNAME=bar")
        assert Settings().home == expected_home
        assert Settings().home != "foo"
        assert Settings().server.database.name == expected_db_name
        assert Settings().server.database.name != "bar"

    def test_environment_variables_take_precedence_over_toml_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        temporary_toml_file: Callable[[str], None],
    ):
        """
        Test to ensure that fields with multiple validation aliases respect the
        expected precedence of sources.

        Regression test for https://github.com/PrefectHQ/prefect/issues/15981
        """
        for env_var in os.environ:
            if env_var.startswith("PREFECT_"):
                monkeypatch.delenv(env_var, raising=False)

        monkeypatch.setenv("PREFECT_SERVER_ALLOW_EPHEMERAL_MODE", "false")

        temporary_toml_file({"server": {"ephemeral": {"enabled": "true"}}})

        assert not Settings().server.ephemeral.enabled
        assert not PREFECT_SERVER_ALLOW_EPHEMERAL_MODE.value()

    def test_handle_profile_settings_without_active_profile(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        profiles_path = tmp_path / "profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))

        profiles_path.write_text(
            textwrap.dedent(
                """
                """
            )
        )

        # Should default to ephemeral profile
        assert Settings().server.ephemeral.enabled

    def test_handle_profile_settings_with_invalid_active_profile(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        profiles_path = tmp_path / "profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))

        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.bar]
                PREFECT_LOGGING_LEVEL = "DEBUG"
                """
            )
        )

        # Should default to ephemeral profile
        assert Settings().server.ephemeral.enabled
        assert Settings().logging.level != "DEBUG"

    def test_handle_profile_settings_with_missing_profile_data(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        profiles_path = tmp_path / "profiles.toml"

        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))

        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "bar"
                """
            )
        )

        # Should default to ephemeral profile
        assert Settings().server.ephemeral.enabled

    def test_prefect_home_determines_profiles_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        this is a regression test for https://github.com/PrefectHQ/prefect/issues/17068

        Verify PREFECT_HOME is used to locate profiles.toml when no explicit
        PREFECT_PROFILES_PATH is set.
        """
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        home_dir = tmp_path / "custom_home"
        home_dir.mkdir()
        profile_path = home_dir / "profiles.toml"
        profile_path.write_text(
            textwrap.dedent(
                """
                active = "test"

                [profiles.test]
                PREFECT_API_KEY = "test_key"
                """
            )
        )

        monkeypatch.setenv("PREFECT_HOME", str(home_dir))
        monkeypatch.delenv("PREFECT_PROFILES_PATH", raising=False)

        assert Settings().home == home_dir
        assert Settings().profiles_path == profile_path
        assert (k := Settings().api.key) and k.get_secret_value() == "test_key"

    def test_prefect_home_and_prefect_profiles_are_both_respected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        Verify that PREFECT_HOME and PREFECT_PROFILES_PATH are both respected when
        both are set, even if PREFECT_PROFILES_PATH is not in the default location
        relative to PREFECT_HOME.
        """
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        home_dir = tmp_path / "custom_home"
        some_other_dir = tmp_path / "some_other_dir"
        home_dir.mkdir()
        some_other_dir.mkdir()
        profile_path = some_other_dir / "profiles.toml"
        profile_path.write_text(
            textwrap.dedent(
                """
                active = "test"

                [profiles.test]
                PREFECT_API_KEY = "test_key"
                """
            )
        )

        monkeypatch.setenv("PREFECT_HOME", str(home_dir))
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profile_path))

        assert Settings().home == home_dir
        assert Settings().profiles_path == profile_path
        assert (k := Settings().api.key) and k.get_secret_value() == "test_key"


class TestLoadProfiles:
    @pytest.fixture(autouse=True)
    def temporary_profiles_path(self, tmp_path: Path):
        path = tmp_path / "profiles.toml"
        with temporary_settings(updates={PREFECT_PROFILES_PATH: path}):
            yield path

    def test_load_profiles_no_profiles_file(self):
        assert load_profiles()

    def test_env_variables_respected_when_no_profiles_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/15981
        """
        for env_var in os.environ:
            if env_var.startswith("PREFECT_"):
                monkeypatch.delenv(env_var, raising=False)

        monkeypatch.setenv("PREFECT_SERVER_ALLOW_EPHEMERAL_MODE", "false")

        # Will be true if the profile is incorrectly taking priority
        assert not Settings().server.ephemeral.enabled
        assert not PREFECT_SERVER_ALLOW_EPHEMERAL_MODE.value()

    def test_load_profiles_missing_ephemeral(
        self,
        temporary_profiles_path: Path,
    ):
        temporary_profiles_path.write_text(
            textwrap.dedent(
                """
                [profiles.foo]
                PREFECT_API_KEY = "bar"
                """
            )
        )
        assert load_profiles()["foo"].settings == {PREFECT_API_KEY: "bar"}
        assert isinstance(load_profiles()["ephemeral"].settings, dict)

    def test_load_profiles_only_active_key(self, temporary_profiles_path: Path):
        temporary_profiles_path.write_text(
            textwrap.dedent(
                """
                active = "ephemeral"
                """
            )
        )
        assert load_profiles().active_name == "ephemeral"
        assert isinstance(load_profiles()["ephemeral"].settings, dict)

    def test_load_profiles_empty_file(self, temporary_profiles_path: Path):
        temporary_profiles_path.touch()
        assert load_profiles().active_name == "ephemeral"
        assert isinstance(load_profiles()["ephemeral"].settings, dict)

    def test_load_profiles_with_ephemeral(self, temporary_profiles_path: Path):
        temporary_profiles_path.write_text(
            """
            [profiles.ephemeral]
            PREFECT_API_KEY = "foo"

            [profiles.bar]
            PREFECT_API_KEY = "bar"
            """
        )
        profiles = load_profiles()
        expected = {
            "ephemeral": {
                PREFECT_API_KEY: "foo",
                PREFECT_SERVER_EPHEMERAL_ENABLED: "true",  # default value
            },
            "bar": {PREFECT_API_KEY: "bar"},
        }
        for name, settings in expected.items():
            assert profiles[name].settings == settings
            assert profiles[name].source == temporary_profiles_path

    def test_load_profile_ephemeral(self):
        assert load_profile("ephemeral") == Profile(
            name="ephemeral",
            settings={PREFECT_SERVER_EPHEMERAL_ENABLED: "true"},
            source=DEFAULT_PROFILES_PATH,
        )

    def test_load_profile_missing(self):
        with pytest.raises(ValueError, match="Profile 'foo' not found."):
            load_profile("foo")

    def test_load_profile(self, temporary_profiles_path: Path):
        temporary_profiles_path.write_text(
            textwrap.dedent(
                """
                [profiles.foo]
                PREFECT_API_KEY = "bar"
                PREFECT_DEBUG_MODE = 1
                """
            )
        )
        assert load_profile("foo") == Profile(
            name="foo",
            settings={
                PREFECT_API_KEY: "bar",
                PREFECT_DEBUG_MODE: 1,
            },
            source=temporary_profiles_path,
        )

    def test_load_profile_does_not_allow_nested_data(
        self, temporary_profiles_path: Path
    ):
        temporary_profiles_path.write_text(
            textwrap.dedent(
                """
                [profiles.foo]
                PREFECT_API_KEY = "bar"

                [profiles.foo.nested]
                """
            )
        )
        with pytest.raises(UserWarning, match="Setting 'nested' is not recognized"):
            load_profile("foo")

    def test_load_profile_with_invalid_key(self, temporary_profiles_path):
        temporary_profiles_path.write_text(
            textwrap.dedent(
                """
                [profiles.foo]
                test = "unknown-key"
                """
            )
        )
        with pytest.warns(UserWarning, match="Setting 'test' is not recognized"):
            load_profile("foo")


class TestSaveProfiles:
    @pytest.fixture(autouse=True)
    def temporary_profiles_path(self, tmp_path: Path):
        path = tmp_path / "profiles.toml"
        with temporary_settings(updates={PREFECT_PROFILES_PATH: path}):
            yield path

    def test_save_profiles_does_not_include_default(
        self, temporary_profiles_path: Path
    ):
        """
        Including the default has a tendency to bake in settings the user may not want, and
        can prevent them from gaining new defaults.
        """
        save_profiles(ProfilesCollection(active=None, profiles=[]))
        assert "profiles.default" not in temporary_profiles_path.read_text()

    def test_save_profiles_additional_profiles(self, temporary_profiles_path: Path):
        save_profiles(
            ProfilesCollection(
                profiles=[
                    Profile(
                        name="foo",
                        settings={PREFECT_API_KEY: 1},
                        source=temporary_profiles_path,
                    ),
                    Profile(
                        name="bar",
                        settings={PREFECT_API_KEY: 2},
                        source=temporary_profiles_path,
                    ),
                ],
                active=None,
            )
        )
        assert (
            temporary_profiles_path.read_text()
            == textwrap.dedent(
                """
                [profiles.foo]
                PREFECT_API_KEY = "1"

                [profiles.bar]
                PREFECT_API_KEY = "2"
                """
            ).lstrip()
        )


class TestProfile:
    def test_init_casts_names_to_setting_types(self):
        profile = Profile(name="test", settings={"PREFECT_DEBUG_MODE": 1})  # type: ignore
        assert profile.settings == {PREFECT_DEBUG_MODE: 1}

    def test_validate_settings(self):
        profile = Profile(name="test", settings={PREFECT_SERVER_API_PORT: "foo"})
        with pytest.raises(
            ProfileSettingsValidationError, match="should be a valid integer"
        ):
            profile.validate_settings()

    def test_validate_settings_ignores_environment_variables(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """
        If using `context.use_profile` to validate settings, environment variables may
        override the setting and hide validation errors
        """
        monkeypatch.setenv("PREFECT_SERVER_API_PORT", "1234")
        profile = Profile(name="test", settings={PREFECT_SERVER_API_PORT: "foo"})
        with pytest.raises(
            ProfileSettingsValidationError, match="should be a valid integer"
        ):
            profile.validate_settings()

    def test_validate_settings_nested_field_constraints(self):
        """
        Test that nested field constraints are properly validated.
        Regression test for issue #18258: PREFECT_FLOWS_HEARTBEAT_FREQUENCY validation.
        """
        from prefect.settings import PREFECT_FLOWS_HEARTBEAT_FREQUENCY

        # Test invalid value (< 30)
        profile = Profile(
            name="test", settings={PREFECT_FLOWS_HEARTBEAT_FREQUENCY: "5"}
        )
        with pytest.raises(
            ProfileSettingsValidationError,
            match="Input should be greater than or equal to 30",
        ):
            profile.validate_settings()

        # Test valid value (>= 30)
        profile = Profile(
            name="test", settings={PREFECT_FLOWS_HEARTBEAT_FREQUENCY: "40"}
        )
        # Should not raise
        profile.validate_settings()

    @pytest.mark.parametrize(
        "settings",
        [
            {
                "PREFECT_SERVER_DATABASE_TIMEOUT": 99,
                "PREFECT_API_DATABASE_TIMEOUT": 42,
            },
            {
                "PREFECT_API_DATABASE_TIMEOUT": 42,
                "PREFECT_SERVER_DATABASE_TIMEOUT": 99,
            },
        ],
    )
    def test_canonical_name_takes_precedence_over_alias(
        self, settings: dict[str | Setting, int]
    ):
        profile = Profile(name="test", settings=settings)
        assert profile.settings == {PREFECT_SERVER_DATABASE_TIMEOUT: 99}

    def test_alias_casts_to_canonical_setting_when_canonical_missing(self):
        profile = Profile(name="test", settings={"PREFECT_API_DATABASE_TIMEOUT": 42})
        assert profile.settings == {PREFECT_SERVER_DATABASE_TIMEOUT: 42}


class TestCastSettings:
    def test_canonical_setting_wins_over_legacy_setting_object_in_both_orders(self):
        assert _cast_settings(
            {PREFECT_SERVER_DATABASE_TIMEOUT: 99, PREFECT_API_DATABASE_TIMEOUT: 42}
        ) == {PREFECT_SERVER_DATABASE_TIMEOUT: 99}
        assert _cast_settings(
            {PREFECT_API_DATABASE_TIMEOUT: 42, PREFECT_SERVER_DATABASE_TIMEOUT: 99}
        ) == {PREFECT_SERVER_DATABASE_TIMEOUT: 99}

    def test_legacy_setting_object_maps_to_canonical_key(self):
        assert _cast_settings({PREFECT_API_DATABASE_TIMEOUT: 42}) == {
            PREFECT_SERVER_DATABASE_TIMEOUT: 42
        }

    def test_profile_canonicalizes_legacy_setting_object(self):
        profile = Profile(name="test", settings={PREFECT_API_DATABASE_TIMEOUT: 42})
        assert profile.settings == {PREFECT_SERVER_DATABASE_TIMEOUT: 42}

    def test_profile_prefers_canonical_setting_object_over_legacy(self):
        profile = Profile(
            name="test",
            settings={
                PREFECT_SERVER_DATABASE_TIMEOUT: 99,
                PREFECT_API_DATABASE_TIMEOUT: 42,
            },
        )
        assert profile.settings == {PREFECT_SERVER_DATABASE_TIMEOUT: 99}

    def test_legacy_setting_key_looks_up_canonical_entry(self):
        profile = Profile(name="test", settings={PREFECT_SERVER_DATABASE_TIMEOUT: 99})
        assert profile.settings[PREFECT_API_DATABASE_TIMEOUT] == 99
        assert profile.settings.get(PREFECT_API_DATABASE_TIMEOUT) == 99
        assert PREFECT_API_DATABASE_TIMEOUT in profile.settings
        assert profile.settings == {PREFECT_API_DATABASE_TIMEOUT: 99}
        assert profile.to_environment_variables() == {
            "PREFECT_SERVER_DATABASE_TIMEOUT": "99"
        }

    def test_legacy_setting_key_setitem_canonicalizes(self):
        profile = Profile(name="test", settings={})
        profile.settings[PREFECT_API_DATABASE_TIMEOUT] = 42
        assert profile.settings == {PREFECT_SERVER_DATABASE_TIMEOUT: 42}
        assert profile.to_environment_variables() == {
            "PREFECT_SERVER_DATABASE_TIMEOUT": "42"
        }

    def test_settings_equality_with_legacy_keys(self):
        profile = Profile(name="test", settings={PREFECT_SERVER_DATABASE_TIMEOUT: 99})
        assert profile.settings == {PREFECT_API_DATABASE_TIMEOUT: 99}
        assert profile.settings != {PREFECT_API_DATABASE_TIMEOUT: 100}
        assert not (profile.settings != {PREFECT_API_DATABASE_TIMEOUT: 99})
        assert profile.settings != {PREFECT_LOGGING_LEVEL: None}

    def test_settings_union_canonicalizes_legacy_keys(self):
        profile = Profile(name="test", settings={PREFECT_SERVER_DATABASE_TIMEOUT: 99})
        profile.settings |= {PREFECT_API_DATABASE_TIMEOUT: 42}
        assert profile.settings == {PREFECT_SERVER_DATABASE_TIMEOUT: 42}
        assert profile.to_environment_variables() == {
            "PREFECT_SERVER_DATABASE_TIMEOUT": "42"
        }

        profile2 = Profile(name="test", settings={PREFECT_SERVER_DATABASE_TIMEOUT: 99})
        profile2.settings |= {"PREFECT_API_DATABASE_TIMEOUT": 42}
        assert profile2.settings == {PREFECT_SERVER_DATABASE_TIMEOUT: 42}

    def test_settings_or_returns_canonical_keys(self):
        profile = Profile(name="test", settings={PREFECT_SERVER_DATABASE_TIMEOUT: 99})
        merged = profile.settings | {PREFECT_API_DATABASE_TIMEOUT: 42}
        assert merged == {PREFECT_SERVER_DATABASE_TIMEOUT: 42}
        assert PREFECT_SERVER_DATABASE_TIMEOUT in merged
        assert PREFECT_API_DATABASE_TIMEOUT in merged

        reversed = {PREFECT_API_DATABASE_TIMEOUT: 42} | profile.settings
        assert reversed == {PREFECT_SERVER_DATABASE_TIMEOUT: 99}

    def test_default_settings_not_marked_as_set(self):
        profile = Profile(name="test")
        assert "settings" not in profile.model_dump(exclude_unset=True)

        profile_with_settings = Profile(
            name="test", settings={PREFECT_SERVER_DATABASE_TIMEOUT: 99}
        )
        assert "settings" in profile_with_settings.model_dump(exclude_unset=True)


class TestInvalidProfileValues:
    """
    Regression tests for https://github.com/PrefectHQ/prefect/issues/16813

    An invalid value in the active profile failed every command with a
    validation error, including `prefect config unset`, which is needed to fix
    it. Commands that repair profiles now skip the value with a warning; all
    others still fail.
    """

    @pytest.fixture
    def profiles_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "profiles.toml"
        monkeypatch.setattr(sys, "argv", ["prefect", "config", "view"])
        monkeypatch.delenv("PREFECT_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_UNIT_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(path))
        return path

    def test_invalid_profile_value_is_ignored_with_a_warning(self, profiles_path: Path):
        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_SERVER_API_PORT = "not-a-port"
                PREFECT_API_URL = "http://localhost:4200/api"
                """
            )
        )

        with pytest.warns(UserWarning, match="PREFECT_SERVER_API_PORT") as record:
            settings = Settings()

        assert "prefect --profile foo config unset PREFECT_SERVER_API_PORT" in str(
            record[0].message
        )
        # The invalid value falls back to the default...
        assert settings.server.api.port == 4200
        # ...and the valid values in the same profile still load.
        assert settings.api.url == "http://localhost:4200/api"

    @pytest.mark.parametrize(
        "toml_value",
        ['"{not-json secret-token"', '{ X-Secret = "secret-token" }'],
    )
    def test_undecodable_profile_value_is_ignored_with_a_warning(
        self, profiles_path: Path, toml_value: str
    ):
        profiles_path.write_text(
            'active = "foo"\n\n'
            f"[profiles.foo]\nPREFECT_CLIENT_CUSTOM_HEADERS = {toml_value}\n"
        )

        with pytest.warns(UserWarning, match="PREFECT_CLIENT_CUSTOM_HEADERS") as record:
            settings = Settings()

        assert all("secret-token" not in str(warning.message) for warning in record)
        assert settings.client.custom_headers == {}

    @pytest.mark.parametrize(
        "setting, toml_value",
        [
            ("PREFECT_SERVER_API_PORT", '"not-a-port"'),
            ("PREFECT_CLIENT_CUSTOM_HEADERS", '"{not-json"'),
        ],
        ids=["invalid", "undecodable"],
    )
    def test_invalid_profile_value_raises_outside_profile_recovery(
        self,
        profiles_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        setting: str,
        toml_value: str,
    ):
        profiles_path.write_text(
            f'active = "foo"\n\n[profiles.foo]\n{setting} = {toml_value}\n'
        )
        monkeypatch.setattr(sys, "argv", ["prefect", "server", "start"])

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            # As before: a pydantic validation error or a JSON decoding error.
            with pytest.raises(ValueError):
                Settings()

    def test_invalid_profile_value_violating_a_field_constraint_is_ignored(
        self, profiles_path: Path
    ):
        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_FLOWS_HEARTBEAT_FREQUENCY = "5"
                """
            )
        )

        with pytest.warns(UserWarning, match="greater than or equal to 30"):
            settings = Settings()

        assert (
            settings.flows.heartbeat_frequency
            == FlowsSettings.model_fields["heartbeat_frequency"].default
        )

    def test_valid_profile_values_do_not_warn(self, profiles_path: Path):
        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_SERVER_API_PORT = "4300"
                PREFECT_FLOWS_HEARTBEAT_FREQUENCY = "40"
                """
            )
        )

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            settings = Settings()

        assert settings.server.api.port == 4300
        assert settings.flows.heartbeat_frequency == 40

    def test_warning_does_not_include_the_invalid_value(self, profiles_path: Path):
        # The value may be a secret, such as an API key written as a number.
        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_API_KEY = 123456789
                """
            )
        )

        with pytest.warns(UserWarning, match="PREFECT_API_KEY") as record:
            settings = Settings()

        assert all("123456789" not in str(warning.message) for warning in record)
        assert settings.api.key is None

    def test_warning_names_the_legacy_key_used_in_the_profile(
        self, profiles_path: Path
    ):
        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_API_DATABASE_TIMEOUT = "abc"
                """
            )
        )

        with pytest.warns(UserWarning, match="PREFECT_API_DATABASE_TIMEOUT"):
            settings = Settings()

        assert (
            settings.server.database.timeout
            == ServerDatabaseSettings.model_fields["timeout"].default
        )

    def test_value_that_needs_other_settings_to_validate_is_left_to_the_model(
        self, profiles_path: Path
    ):
        # `profiles_path` is validated with the model's other values, which a
        # check of the value on its own does not have.
        profiles_path.write_text(
            textwrap.dedent(
                """
                active = "foo"

                [profiles.foo]
                PREFECT_PROFILES_PATH = "$PREFECT_HOME/other.toml"
                """
            )
        )

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            settings = Settings()

        # The environment variable outranks the profile.
        assert settings.profiles_path == profiles_path


class TestUpdateCurrentProfile:
    """
    Regression tests for https://github.com/PrefectHQ/prefect/issues/16813

    Updating a profile validates the whole merged profile. In `prefect config
    set`, a value that was already invalid must not block writing another
    setting.
    """

    @pytest.fixture(autouse=True)
    def temporary_profiles_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Generator[Path, None, None]:
        monkeypatch.setattr(sys, "argv", ["prefect", "config", "set"])
        path = tmp_path / "profiles.toml"
        with temporary_settings(updates={"PREFECT_PROFILES_PATH": path}):
            yield path

    @pytest.fixture
    def current_profile(self) -> Generator[Profile, None, None]:
        profile = Profile(
            name="foo", settings={"PREFECT_SERVER_API_PORT": "not-a-port"}
        )
        save_profiles(ProfilesCollection(profiles=[profile], active="foo"))
        with prefect.context.SettingsContext(
            profile=profile, settings=get_current_settings()
        ):
            yield profile

    @staticmethod
    def _by_name(profile: Profile) -> dict[str, Any]:
        return {setting.name: value for setting, value in profile.settings.items()}

    def test_unrelated_invalid_setting_warns_and_update_is_saved(
        self, current_profile: Profile
    ):
        with pytest.warns(UserWarning, match="PREFECT_SERVER_API_PORT"):
            updated = update_current_profile(
                {"PREFECT_API_URL": "http://localhost:4200/api"}
            )

        assert self._by_name(updated)["PREFECT_API_URL"] == "http://localhost:4200/api"
        # The invalid value is reported, not silently dropped or rewritten.
        assert self._by_name(updated)["PREFECT_SERVER_API_PORT"] == "not-a-port"

        saved = self._by_name(load_profiles()["foo"])
        assert saved["PREFECT_API_URL"] == "http://localhost:4200/api"
        assert saved["PREFECT_SERVER_API_PORT"] == "not-a-port"

    def test_unrelated_invalid_setting_raises_outside_profile_recovery(
        self, current_profile: Profile, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(sys, "argv", ["prefect", "cloud", "login"])

        with pytest.raises(ProfileSettingsValidationError):
            update_current_profile({"PREFECT_API_URL": "http://localhost:4200/api"})

        assert "PREFECT_API_URL" not in self._by_name(load_profiles()["foo"])

    def test_invalid_value_in_the_update_itself_still_raises(
        self, current_profile: Profile
    ):
        with pytest.raises(ProfileSettingsValidationError) as exc_info:
            update_current_profile({"PREFECT_FLOWS_HEARTBEAT_FREQUENCY": "5"})

        # Only the setting being written is reported as blocking.
        assert [setting.name for setting, _ in exc_info.value.errors] == [
            "PREFECT_FLOWS_HEARTBEAT_FREQUENCY"
        ]
        # Nothing was written.
        assert "PREFECT_FLOWS_HEARTBEAT_FREQUENCY" not in self._by_name(
            load_profiles()["foo"]
        )

    def test_invalid_union_value_in_the_update_itself_still_raises(
        self, current_profile: Profile
    ):
        # A union field reports one error per member type, below the field's path.
        with pytest.raises(ProfileSettingsValidationError) as exc_info:
            update_current_profile({"PREFECT_FLOWS_DEFAULT_RETRY_DELAY_SECONDS": "abc"})

        assert [setting.name for setting, _ in exc_info.value.errors] == [
            "PREFECT_FLOWS_DEFAULT_RETRY_DELAY_SECONDS"
        ]
        assert "PREFECT_FLOWS_DEFAULT_RETRY_DELAY_SECONDS" not in self._by_name(
            load_profiles()["foo"]
        )


class TestIsProfileRecoveryCommand:
    @pytest.mark.parametrize(
        "argv",
        [
            ["prefect", "config", "unset", "PREFECT_API_KEY"],
            ["/usr/local/bin/prefect", "profile", "use", "foo"],
            ["prefect", "profiles", "ls"],
            ["C:\\venv\\Scripts\\prefect.exe", "config", "view"],
            ["/venv/lib/prefect/__main__.py", "config", "view"],
            ["prefect", "--profile", "foo", "config", "unset", "X"],
            ["prefect", "-p", "foo", "--no-prompt", "profile", "ls"],
            ["prefect", "--profile=foo", "config", "view"],
        ],
    )
    def test_profile_and_config_commands(self, argv: list[str]):
        assert _is_profile_recovery_command(argv)

    @pytest.mark.parametrize(
        "argv",
        [
            [],
            ["prefect"],
            ["prefect", "server", "start"],
            ["prefect", "--profile", "config", "server", "start"],
            ["prefect", "flow", "serve", "config"],
            ["/usr/bin/pytest", "config"],
            ["my_flow.py", "profile"],
        ],
    )
    def test_other_commands_and_programs(self, argv: list[str]):
        assert not _is_profile_recovery_command(argv)

    @pytest.mark.parametrize(
        "orig_argv, expected",
        [
            (["python", "-m", "prefect", "config", "unset", "X"], True),
            (["python", "-X", "dev", "-m", "prefect", "profile", "ls"], True),
            (["python", "-m", "prefect", "server", "start"], False),
            (["python", "-m", "other", "config"], False),
        ],
    )
    def test_python_dash_m_while_prefect_is_imported(
        self, monkeypatch: pytest.MonkeyPatch, orig_argv: list[str], expected: bool
    ):
        monkeypatch.setattr(sys, "argv", ["-m"])
        monkeypatch.setattr(sys, "orig_argv", orig_argv)

        assert _is_profile_recovery_command() is expected


class TestProfilesCollection:
    def test_init_stores_single_profile(self):
        profile = Profile(name="test", settings={})
        profiles = ProfilesCollection(profiles=[profile])
        assert profiles.profiles_by_name == {"test": profile}
        assert profiles.active_name is None

    def test_init_stores_multiple_profile(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar])
        assert profiles.profiles_by_name == {"foo": foo, "bar": bar}
        assert profiles.active_name is None

    def test_init_sets_active_name(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active="foo")
        assert profiles.active_name == "foo"

    def test_init_sets_active_name_even_if_not_present(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active="foobar")
        assert profiles.active_name == "foobar"

    def test_getitem_retrieves_profiles(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar])
        assert profiles["foo"] is foo
        assert profiles["bar"] is bar

    def test_getitem_with_invalid_key(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar])
        with pytest.raises(KeyError):
            profiles["test"]

    def test_iter_retrieves_profile_names(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar])
        assert tuple(sorted(profiles)) == ("bar", "foo")

    def test_names_property(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active="foo")
        assert profiles.names == {"foo", "bar"}

    def test_active_profile_property(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active="foo")
        assert profiles.active_profile == foo

    def test_active_profile_property_null_active(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        assert profiles.active_profile is None

    def test_active_profile_property_missing_active(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active="foobar")
        with pytest.raises(KeyError):
            profiles.active_profile

    def test_set_active_profile(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        assert profiles.set_active("foo") is None
        assert profiles.active_name == "foo"
        assert profiles.active_profile is foo

    def test_set_active_profile_with_missing_name(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        with pytest.raises(ValueError, match="Unknown profile name"):
            profiles.set_active("foobar")

    def test_set_active_profile_with_null_name(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        assert profiles.set_active(None) is None
        assert profiles.active_name is None
        assert profiles.active_profile is None

    def test_add_profile(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo], active=None)
        assert "bar" not in profiles.names
        profiles.add_profile(bar)
        assert "bar" in profiles.names
        assert profiles["bar"] is bar

    def test_add_profile_already_exists(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        with pytest.raises(ValueError, match="already exists in collection"):
            profiles.add_profile(bar)

    def test_remove_profiles(self):
        foo = Profile(name="foo", settings={})
        bar = Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        assert "bar" in profiles
        profiles.remove_profile("bar")
        assert "bar" not in profiles

    def test_remove_profile_does_not_exist(self):
        foo = Profile(name="foo", settings={})
        Profile(name="bar", settings={})
        profiles = ProfilesCollection(profiles=[foo], active=None)
        assert "bar" not in profiles.names
        with pytest.raises(KeyError):
            profiles.remove_profile("bar")

    def test_update_profile_adds_key(self):
        profiles = ProfilesCollection(profiles=[Profile(name="test", settings={})])
        profiles.update_profile(name="test", settings={PREFECT_API_URL: "hello"})
        assert profiles["test"].settings == {PREFECT_API_URL: "hello"}

    def test_update_profile_updates_key(self):
        profiles = ProfilesCollection(profiles=[Profile(name="test", settings={})])
        profiles.update_profile(name="test", settings={PREFECT_API_URL: "hello"})
        assert profiles["test"].settings == {PREFECT_API_URL: "hello"}
        profiles.update_profile(name="test", settings={PREFECT_API_URL: "goodbye"})
        assert profiles["test"].settings == {PREFECT_API_URL: "goodbye"}

    def test_update_profile_removes_key(self):
        profiles = ProfilesCollection(profiles=[Profile(name="test", settings={})])
        profiles.update_profile(name="test", settings={PREFECT_API_URL: "hello"})
        assert profiles["test"].settings == {PREFECT_API_URL: "hello"}
        profiles.update_profile(name="test", settings={PREFECT_API_URL: None})
        assert profiles["test"].settings == {}

    def test_update_profile_mixed_add_and_update(self):
        profiles = ProfilesCollection(profiles=[Profile(name="test", settings={})])
        profiles.update_profile(name="test", settings={PREFECT_API_URL: "hello"})
        assert profiles["test"].settings == {PREFECT_API_URL: "hello"}
        profiles.update_profile(
            name="test",
            settings={PREFECT_API_URL: "goodbye", PREFECT_LOGGING_LEVEL: "DEBUG"},
        )
        assert profiles["test"].settings == {
            PREFECT_API_URL: "goodbye",
            PREFECT_LOGGING_LEVEL: "DEBUG",
        }

    def test_update_profile_retains_existing_keys(self):
        profiles = ProfilesCollection(profiles=[Profile(name="test", settings={})])
        profiles.update_profile(name="test", settings={PREFECT_API_URL: "hello"})
        assert profiles["test"].settings == {PREFECT_API_URL: "hello"}
        profiles.update_profile(name="test", settings={PREFECT_LOGGING_LEVEL: "DEBUG"})
        assert profiles["test"].settings == {
            PREFECT_API_URL: "hello",
            PREFECT_LOGGING_LEVEL: "DEBUG",
        }

    def test_without_profile_source(self):
        foo = Profile(name="foo", settings={}, source=Path("/foo"))
        bar = Profile(name="bar", settings={}, source=Path("/bar"))
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        new_profiles = profiles.without_profile_source(Path("/foo"))
        assert new_profiles.names == {"bar"}
        assert profiles.names == {"foo", "bar"}, "Original object not mutated"

    def test_without_profile_source_retains_nulls(self):
        foo = Profile(name="foo", settings={}, source=Path("/foo"))
        bar = Profile(name="bar", settings={}, source=None)
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        new_profiles = profiles.without_profile_source(Path("/foo"))
        assert new_profiles.names == {"bar"}
        assert profiles.names == {"foo", "bar"}, "Original object not mutated"

    def test_without_profile_source_handles_null_input(self):
        foo = Profile(name="foo", settings={}, source=Path("/foo"))
        bar = Profile(name="bar", settings={}, source=None)
        profiles = ProfilesCollection(profiles=[foo, bar], active=None)
        new_profiles = profiles.without_profile_source(None)
        assert new_profiles.names == {"foo"}
        assert profiles.names == {"foo", "bar"}, "Original object not mutated"

    def test_equality(self):
        foo = Profile(name="foo", settings={}, source=Path("/foo"))
        bar = Profile(name="bar", settings={}, source=Path("/bar"))

        assert ProfilesCollection(profiles=[foo, bar]) == ProfilesCollection(
            profiles=[foo, bar]
        ), "Same definition should be equal"

        assert ProfilesCollection(
            profiles=[foo, bar], active=None
        ) == ProfilesCollection(profiles=[foo, bar]), (
            "Explicit and implicit null active should be equal"
        )

        assert ProfilesCollection(
            profiles=[foo, bar], active="foo"
        ) != ProfilesCollection(profiles=[foo, bar]), (
            "One null active should be inequal"
        )

        assert ProfilesCollection(
            profiles=[foo, bar], active="foo"
        ) != ProfilesCollection(profiles=[foo, bar], active="bar"), (
            "Different active should be inequal"
        )

        assert ProfilesCollection(profiles=[foo, bar]) == ProfilesCollection(
            profiles=[
                Profile(name="foo", settings={}, source=Path("/foo")),
                Profile(name="bar", settings={}, source=Path("/bar")),
            ]
        ), "Comparison of profiles should use equality not identity"

        assert ProfilesCollection(profiles=[foo, bar]) != ProfilesCollection(
            profiles=[foo]
        ), "Missing profile should be inequal"

        assert ProfilesCollection(profiles=[foo, bar]) != ProfilesCollection(
            profiles=[
                foo,
                Profile(
                    name="bar", settings={PREFECT_API_KEY: "test"}, source=Path("/bar")
                ),
            ]
        ), "Changed profile settings should be inequal"

        assert ProfilesCollection(profiles=[foo, bar]) != ProfilesCollection(
            profiles=[
                foo,
                Profile(name="bar", settings={}, source=Path("/new-path")),
            ]
        ), "Changed profile source should be inequal"


class TestSettingValues:
    @pytest.fixture(autouse=True)
    def clear_env_vars(self, monkeypatch: pytest.MonkeyPatch):
        for env_var in os.environ:
            if env_var.startswith("PREFECT_"):
                monkeypatch.delenv(env_var, raising=False)

    @pytest.fixture(scope="function", params=list(SUPPORTED_SETTINGS.keys()))
    def setting_and_value_and_expected_value(
        self, request: pytest.FixtureRequest
    ) -> tuple[str, Any, Any]:
        setting = request.param
        return (
            setting,
            SUPPORTED_SETTINGS[setting]["test_value"],
            SUPPORTED_SETTINGS[setting].get("expected_value", ...),
        )

    @pytest.fixture(autouse=True)
    def temporary_profiles_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Generator[Path, None, None]:
        path = tmp_path / "profiles.toml"
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(path))
        yield path

    def check_setting_value(
        self,
        setting: str,
        value: Any,
        expected_value: Any = ...,
    ):
        # create new root context to pick up the env var changes
        warnings.filterwarnings("ignore", category=UserWarning)
        with prefect.context.root_settings_context():
            field_name = _env_var_to_accessor(setting)
            current_settings = get_current_settings()
            # get value from settings object
            settings_value = get_from_dict(current_settings.model_dump(), field_name)

            if isinstance(settings_value, pydantic.SecretStr):
                settings_value = settings_value.get_secret_value()

            if setting == "PREFECT_LOGGING_EXTRA_LOGGERS":
                assert isinstance(settings_value, list)
                settings_value.sort()
                value.sort()
                assert sorted(settings_value) == sorted(value)
                legacy_value = getattr(prefect.settings, setting).value()
                assert isinstance(legacy_value, list)
                legacy_value.sort()
                assert legacy_value == value
                env_value = current_settings.to_environment_variables(
                    exclude_unset=True
                )[setting]
                assert env_value.split(",") == to_jsonable_python(value)
            elif setting == "PREFECT_CLIENT_CUSTOM_HEADERS":
                # this setting starts as a string and loads as a dictionary
                assert settings_value == json.loads(value)
                # get value from legacy setting object
                assert getattr(prefect.settings, setting).value() == json.loads(value)
            else:
                if expected_value is ...:
                    expected_value = value
                assert settings_value == expected_value
                # get value from legacy setting object
                assert getattr(prefect.settings, setting).value() == expected_value
                # ensure the value gets added to the environment variables, but "legacy" will use
                # their updated name
                if not SUPPORTED_SETTINGS[setting].get("legacy"):
                    assert current_settings.to_environment_variables(
                        exclude_unset=True
                    )[setting] == _to_environment_variable_value(
                        to_jsonable_python(expected_value)
                    )

    def test_set_via_env_var(
        self,
        setting_and_value_and_expected_value: tuple[str, Any, Any],
        monkeypatch: pytest.MonkeyPatch,
    ):
        setting, value, expected_value = setting_and_value_and_expected_value

        if (
            setting == "PREFECT_TEST_SETTING"
            or setting == "PREFECT_TESTING_TEST_SETTING"
        ):
            monkeypatch.setenv("PREFECT_TEST_MODE", "True")

        # mock set the env var
        monkeypatch.setenv(setting, _to_environment_variable_value(value))

        self.check_setting_value(setting, value, expected_value)

    def test_set_via_profile(
        self,
        temporary_profiles_path: Path,
        setting_and_value_and_expected_value: tuple[str, Any, Any],
        monkeypatch: pytest.MonkeyPatch,
    ):
        setting, value, expected_value = setting_and_value_and_expected_value
        if setting == "PREFECT_PROFILES_PATH":
            pytest.skip("Profiles path cannot be set via a profile")
        if (
            setting == "PREFECT_TEST_SETTING"
            or setting == "PREFECT_TESTING_TEST_SETTING"
        ):
            # PREFECT_TEST_MODE is used to set PREFECT_TEST_SETTING which messes
            # with profile loading
            pytest.skip("Can only set PREFECT_TESTING_TEST_SETTING when in test mode")

        with open(temporary_profiles_path, "w") as f:
            toml.dump(
                {
                    "active": "test",
                    "profiles": {"test": {setting: to_jsonable_python(value)}},
                },
                f,
            )

        self.check_setting_value(setting, value, expected_value)

    def test_set_via_dot_env_file(
        self,
        setting_and_value_and_expected_value: tuple[str, Any, Any],
        temporary_env_file: Callable[[str], None],
        monkeypatch: pytest.MonkeyPatch,
    ):
        setting, value, expected_value = setting_and_value_and_expected_value
        if setting == "PREFECT_PROFILES_PATH":
            monkeypatch.delenv("PREFECT_PROFILES_PATH", raising=False)
        if (
            setting == "PREFECT_TEST_SETTING"
            or setting == "PREFECT_TESTING_TEST_SETTING"
        ):
            monkeypatch.setenv("PREFECT_TEST_MODE", "True")

        temporary_env_file(f"{setting}={_to_environment_variable_value(value)}")

        self.check_setting_value(setting, value, expected_value)

    def test_set_via_prefect_toml_file(
        self,
        setting_and_value_and_expected_value: tuple[str, Any, Any],
        temporary_toml_file: Callable[[dict[str, Any], Path], None],
        monkeypatch: pytest.MonkeyPatch,
    ):
        setting, value, expected_value = setting_and_value_and_expected_value
        if setting == "PREFECT_PROFILES_PATH":
            monkeypatch.delenv("PREFECT_PROFILES_PATH", raising=False)
        if (
            setting == "PREFECT_TEST_SETTING"
            or setting == "PREFECT_TESTING_TEST_SETTING"
        ):
            monkeypatch.setenv("PREFECT_TEST_MODE", "True")

        settings_fields = _get_settings_fields(prefect.settings.Settings)
        toml_dict = {}
        set_in_dict(
            toml_dict, settings_fields[setting].accessor, to_jsonable_python(value)
        )
        temporary_toml_file(toml_dict)

        self.check_setting_value(setting, value, expected_value)

    def test_set_via_pyproject_toml_file(
        self,
        setting_and_value_and_expected_value: tuple[str, Any, Any],
        temporary_toml_file: Callable[[dict[str, Any], Path], None],
        monkeypatch: pytest.MonkeyPatch,
    ):
        setting, value, expected_value = setting_and_value_and_expected_value
        if setting == "PREFECT_PROFILES_PATH":
            monkeypatch.delenv("PREFECT_PROFILES_PATH", raising=False)
        if (
            setting == "PREFECT_TEST_SETTING"
            or setting == "PREFECT_TESTING_TEST_SETTING"
        ):
            monkeypatch.setenv("PREFECT_TEST_MODE", "True")

        settings_fields = _get_settings_fields(prefect.settings.Settings)
        toml_dict = {}
        set_in_dict(
            toml_dict,
            f"tool.prefect.{settings_fields[setting].accessor}",
            to_jsonable_python(value),
        )
        temporary_toml_file(toml_dict, path=Path("pyproject.toml"))

        self.check_setting_value(setting, value, expected_value)

    def test_db_vacuum_event_retention_overrides_via_toml(
        self,
        tmp_path: Path,
    ):
        """Dictionary-based settings should be configurable via TOML."""
        # Write TOML manually because toml.dump treats dotted keys as nested
        # tables, but event types like "prefect.flow-run.heartbeat" need to be
        # quoted literal keys.
        toml_content = textwrap.dedent("""\
            [server.services.db_vacuum.event_retention_overrides]
            "prefect.flow-run.heartbeat" = 3600
            "prefect.custom-event" = 86400
        """)
        toml_file = tmp_path / "prefect.toml"
        toml_file.write_text(toml_content)

        with tmpchdir(str(tmp_path)):
            with prefect.context.root_settings_context():
                overrides = get_current_settings().server.services.db_vacuum.event_retention_overrides
                assert overrides == {
                    "prefect.flow-run.heartbeat": timedelta(hours=1),
                    "prefect.custom-event": timedelta(days=1),
                }


class TestClientCustomHeadersSetting:
    """Test the PREFECT_CLIENT_CUSTOM_HEADERS setting."""

    def test_default_empty_dict(self):
        """Test that custom headers default to empty dict."""
        from prefect.settings import get_current_settings

        settings = get_current_settings()
        assert settings.client.custom_headers == {}
        assert isinstance(settings.client.custom_headers, dict)

    def test_set_via_temporary_settings(self):
        """Test setting custom headers via temporary_settings."""
        from prefect.settings import get_current_settings

        custom_headers = {
            "X-Test-Header": "test-value",
            "Authorization": "Bearer token123",
        }

        with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
            settings = get_current_settings()
            assert settings.client.custom_headers == custom_headers

    def test_json_string_parsing(self, monkeypatch: pytest.MonkeyPatch):
        """Test that JSON string values are parsed correctly."""
        json_value = '{"X-Json-Header": "json-value", "Api-Key": "secret123"}'
        monkeypatch.setenv("PREFECT_CLIENT_CUSTOM_HEADERS", json_value)

        # Create a new settings instance to pick up the env var
        from prefect.settings.models.root import Settings

        settings = Settings()
        expected = {"X-Json-Header": "json-value", "Api-Key": "secret123"}
        assert settings.client.custom_headers == expected

    def test_invalid_json_string_raises_error(self, monkeypatch: pytest.MonkeyPatch):
        """Test that invalid JSON raises appropriate error."""
        monkeypatch.setenv("PREFECT_CLIENT_CUSTOM_HEADERS", "not-valid-json")

        from pydantic_settings.exceptions import SettingsError

        with pytest.raises(SettingsError):
            from prefect.settings.models.root import Settings

            Settings()

    def test_non_string_values_raise_error(self):
        """Test that non-string header values raise validation error."""
        import pydantic

        invalid_headers = {
            "X-Test-Header": 123,  # Integer instead of string
            "X-Another": "valid",
        }

        with pytest.raises(pydantic.ValidationError):
            with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: invalid_headers}):
                from prefect.settings import get_current_settings

                get_current_settings()

    def test_non_string_keys_raise_error(self):
        """Test that non-string header keys raise validation error."""
        import pydantic

        invalid_headers = {
            123: "value",  # Integer key instead of string
            "valid-key": "valid-value",
        }

        with pytest.raises(pydantic.ValidationError):
            with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: invalid_headers}):
                from prefect.settings import get_current_settings

                get_current_settings()

    def test_empty_dict_valid(self):
        """Test that empty dict is valid."""
        from prefect.settings import get_current_settings

        with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: {}}):
            settings = get_current_settings()
            assert settings.client.custom_headers == {}

    def test_unicode_headers_supported(self):
        """Test that unicode values are supported."""
        from prefect.settings import get_current_settings

        unicode_headers = {
            "X-Unicode-Test": "value with émojis 🚀",
            "X-Chinese": "中文测试",
        }

        with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: unicode_headers}):
            settings = get_current_settings()
            assert settings.client.custom_headers == unicode_headers

    def test_case_sensitivity_preserved(self):
        """Test that header name case is preserved."""
        from prefect.settings import get_current_settings

        mixed_case_headers = {
            "X-CamelCase-Header": "value1",
            "lowercase-header": "value2",
            "UPPERCASE-HEADER": "value3",
        }

        with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: mixed_case_headers}):
            settings = get_current_settings()
            assert settings.client.custom_headers == mixed_case_headers

    def test_value_as_environment_variable_json_serializable(self):
        from prefect.settings import get_current_settings

        custom_headers = {"X-Test-Header": "test-value"}

        with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
            settings = get_current_settings()
            env_value = settings.to_environment_variables()[
                "PREFECT_CLIENT_CUSTOM_HEADERS"
            ]
            assert json.loads(env_value) == custom_headers

    def test_setting_via_cli_string(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Test setting custom headers via CLI/profile with a JSON string."""
        from prefect.settings.models.root import Settings

        # Clear test mode to ensure profile loading
        monkeypatch.delenv("PREFECT_TESTING_TEST_MODE", raising=False)
        monkeypatch.delenv("PREFECT_TESTING_UNIT_TEST_MODE", raising=False)

        json_string = (
            '{"X-Test-Header": "test-value", "Authorization": "Bearer token123"}'
        )

        # Use a temporary profiles file for isolation
        profiles_path = tmp_path / "profiles.toml"
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))

        # Write a profile with the JSON string value, simulating what `prefect config set` does
        profiles_path.write_text(f"""
active = "test"

[profiles.test]
PREFECT_CLIENT_CUSTOM_HEADERS = '{json_string}'
""")

        # Create a new settings instance that will load from the profiles file
        settings = Settings()
        expected = {"X-Test-Header": "test-value", "Authorization": "Bearer token123"}
        assert settings.client.custom_headers == expected


def test_prefect_custom_sources_satisfy_pydantic_warning_check() -> None:
    class DummySettings(PrefectBaseSettings):
        model_config = build_settings_config()

    sources = (
        PrefectTomlConfigSettingsSource(DummySettings),
        PyprojectTomlConfigSettingsSource(DummySettings),
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        PrefectBaseSettings._settings_warn_unused_config_keys(
            sources,
            DummySettings.model_config,
        )

    assert not caught


class TestServerDocketUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "memory://",
            "redis://redis-host:6379/0",
            "rediss://redis-host:6379/0",
            "redis+sentinel://sentinel-a:26379,sentinel-b:26379/mymaster/0",
            "rediss+sentinel://sentinel-a:26379/mymaster",
        ],
    )
    def test_docket_url_accepts_supported_schemes(self, url: str):
        # The URL is parsed by Docket, not prefect, so the setting must accept
        # every documented scheme unchanged — in particular the redis+sentinel://
        # schemes that pydocket>=0.22.0 resolves through Sentinel (see
        # docs/v3/advanced/self-hosted.mdx).
        settings = Settings(server={"docket": {"url": url}})
        assert settings.server.docket.url.get_secret_value() == url


def test_clear_schedules_on_empty_defaults_to_false():
    assert Settings().deployments.clear_schedules_on_empty is False


class TestWorkerDebugMode:
    def test_worker_debug_mode_defaults_to_false(self):
        settings = Settings()
        assert settings.worker.debug_mode is False

    def test_worker_debug_mode_does_not_set_root_debug_mode(self):
        settings = Settings(worker={"debug_mode": True})
        assert settings.debug_mode is False

    def test_worker_debug_mode_does_not_set_global_logging_level(self):
        settings = Settings(
            worker={"debug_mode": True},
            testing={"test_mode": False},
        )
        assert settings.logging.level != "DEBUG"

    def test_worker_debug_mode_env_not_in_base_environment_as_debug_mode(self):
        with temporary_settings({PREFECT_WORKER_DEBUG_MODE: True}):
            env = get_current_settings().to_environment_variables(exclude_unset=True)
            assert "PREFECT_WORKER_DEBUG_MODE" in env
            assert "PREFECT_DEBUG_MODE" not in env

    def test_root_debug_mode_still_sets_logging_to_debug(self):
        settings = Settings(debug_mode=True)
        assert settings.logging.level == "DEBUG"
        assert settings.internal.logging_level == "DEBUG"

    def test_root_debug_mode_propagates_via_base_environment(self):
        with temporary_settings({PREFECT_DEBUG_MODE: True}):
            env = get_current_settings().to_environment_variables(exclude_unset=True)
            assert "PREFECT_DEBUG_MODE" in env


class TestHomeDependentDefaults:
    def test_copy_with_update_recomputes_home_dependent_defaults(
        self, tmp_path: Path
    ) -> None:
        settings = Settings(home=tmp_path / "old")
        new_home = tmp_path / "new"

        updated = settings.copy_with_update(updates={PREFECT_HOME: new_home})

        assert updated.profiles_path == new_home / "profiles.toml"
        assert updated.results.local_storage_path == new_home / "storage"
        assert updated.logging.config_path == new_home / "logging.yml"
        assert updated.server.memo_store_path == new_home / "memo_store.toml"

    def test_local_storage_path_defaults_to_prefect_home_storage(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        custom_home = tmp_path / "custom_prefect_home"
        monkeypatch.setenv("PREFECT_HOME", str(custom_home))
        settings = Settings()
        assert settings.home == custom_home
        assert settings.results.local_storage_path == custom_home / "storage"
        assert settings.profiles_path == custom_home / "profiles.toml"
        assert settings.server.memo_store_path == custom_home / "memo_store.toml"
        assert settings.logging.config_path == custom_home / "logging.yml"

    def test_local_storage_path_explicit_override(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        custom_home = tmp_path / "custom_prefect_home"
        override_path = tmp_path / "override_storage"
        monkeypatch.setenv("PREFECT_HOME", str(custom_home))
        monkeypatch.setenv("PREFECT_RESULTS_LOCAL_STORAGE_PATH", str(override_path))
        settings = Settings()
        assert settings.home == custom_home
        assert settings.results.local_storage_path == override_path
