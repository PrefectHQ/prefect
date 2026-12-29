# Test Suite

Tests for all Prefect components. Directory structure mirrors `src/prefect/`.

## Key Contracts

- **Server and client test fixtures should not mix.** Server-side tests use a stripped-down client. Do not use `prefect_client` (the full client fixture) in server tests.
- **Prefer real operations over mocks.** Use real flows, deployments, and flow runs where possible. Reserve `unittest.mock` for external services and time-sensitive operations.
- **Tests must be deterministic.** No reliance on timing, ordering, or external state.
- **Both SQLite and PostgreSQL are tested in CI.** Database-related tests run against both.

## Essential Commands

```bash
uv run pytest tests/                          # Run all tests
uv run pytest tests/path.py -k test_name      # Run specific test
uv run pytest tests/module/ -n4               # Run in parallel
uv run pytest tests/path.py -x                # Stop on first failure
uv run pytest tests/path.py -x --tb=short     # Compact tracebacks
```

## Important Fixtures

Shared fixtures live in `fixtures/` (see fixtures/AGENTS.md) and root `conftest.py`. The key distinction:

- **Client-side tests** use `prefect_client` (full SDK client). Do not use in server tests.
- **Server API tests** use `client` / `test_client` (raw httpx/FastAPI against an ephemeral server)
- **Server model/orchestration tests** use `session` (async SQLAlchemy) and pre-built ORM fixtures (`flow`, `flow_run`, `task_run`, `deployment`, etc.)
- `test-projects/` — Sample projects used by CLI/deploy tests. Treat as read-only shared state: under xdist, other tests import and execute modules in these directories (writing `__pycache__`), so copy into `tmp_path` (`shutil.copytree` with `ignore=shutil.ignore_patterns("__pycache__")`) before writing to a project or asserting on its directory contents

## Testing Guidelines

### Database isolation

Tests do not get a clean database by default. If a test depends on the DB starting empty — it counts rows, lists "all X", or asserts on the absence of records — opt in with `@pytest.mark.clear_db`:

```python
@pytest.mark.clear_db                # per-test
async def test_count_flows(): ...

class TestFlowAPI:                   # per-class
    pytestmark = pytest.mark.clear_db

pytestmark = pytest.mark.clear_db    # whole module
```

Tests that create resources with UUID-randomized names, filter by IDs they own, or only interact with responses they create themselves usually do not need this marker. Skipping the clear yields a 25–100% suite speedup, so prefer not adding it unless required.

To check whether a marked file still needs the marker, run it with `--no-clear-db`:

```bash
uv run pytest tests/path/to/file.py --no-clear-db -x
```

If it passes, delete the `pytestmark` (or per-test marker) and commit.

`clear_db` clears the database and the in-memory lease storage only. Other process-global in-memory server singletons (e.g. `task_worker_tracker`, the in-memory worker cleanup queue) persist across tests on the same xdist worker, so tests asserting on their full contents must reset them in a fixture.

### Server tests without a database

Pytest automatically marks tests in `tests/server/` and `tests/events/server/` as `no_db` when their fixtures don't require the database. The SQLite job skips these tests. The canonical job runs them with a guard that fails on SQL, dialect resolution, `create_app()`, or requests to the hosted API.

If a test uses the database without a database fixture, add `@pytest.mark.db` to the test, class, or module. Dialect-specific markers already imply database use. Don't apply `no_db` by hand. Use `clear_db` separately when a test needs an empty database.

### PREFECT_HOME cleanup

`PREFECT_HOME` is a single temp directory created once per test session (`pytest_sessionstart`), not reset between tests. A test that writes a file directly into it (e.g. a PID file) must delete it in fixture teardown, or later tests in the same session can see it as real state.

### Event assertions

Creating a domain object emits a lifecycle event: building a `flow`, `work_pool`, `variable`, block, concurrency limit, etc. (via fixture or model call) emits `prefect.<object>.{created,...}`. Server tests that assert on `AssertingEventsClient` totals or ordering must `AssertingEventsClient.reset()` after fixture setup, so they count only the events from the action under test rather than the events emitted while building fixtures.

### Type Hints
- Full type hints on all test functions and fixtures (Python >=3.12 style: `dict[str, str]`)
- Return type hints on fixtures, omit `-> None` on test functions

### Mocking Strategy
- Use `unittest.mock` only when necessary (external services, time-sensitive operations)
- Use `respx` for HTTP response mocking

### Flaky Tests
We have a workflow that identifies and fixes tests that flake after merging to main. Check CI test output to see which tests are currently slow or flaky.

**Sync flow timeout tests**: the `pytest-timeout` method determines how Prefect enforces `timeout_seconds` on a sync flow that runs in the main thread. Async flows do not use this mechanism and need no marker.

- `method="thread"`: Prefect uses `AlarmCancelScope`, which can interrupt a blocking call. Use this when the flow blocks in one long call, such as `time.sleep(10)`.
- `method="signal"` (the default on Unix): `pytest-timeout` installs a SIGALRM handler, so Prefect uses `WatcherThreadCancelScope`. It raises the timeout only after the current blocking call returns, so the flow must loop over short calls. Set this method explicitly when the test must cover `WatcherThreadCancelScope`.

```python
@pytest.mark.timeout(method="thread")  # AlarmCancelScope interrupts the long sleep
async def test_flows_fail_with_timeout(self): ...
```

When combining `timeout_seconds` flows with concurrency, use a generous timeout (≥ 2s): the heartbeat-thread setup runs inside the flow's timeout scope and can exhaust a tight timeout before the flow body starts, causing pre-`yield` cancellation on contended CI runners.

**CLI tests that disable test mode leak logging config**: the CLI entrypoint calls `setup_logging()` whenever `settings.testing.test_mode` is false (e.g. a fresh profile), which resets the process-wide `prefect` logger levels (dropping DEBUG logs) for unrelated later tests on the same xdist worker. Add an autouse fixture that calls `setup_logging(incremental=False)` on teardown (see `tests/cli/test_config.py`).

Use `retry_asserts` from `prefect._internal.testing` to handle timing-sensitive assertions. Two patterns:

- **Retrying assertions for async event propagation** (most common): wrap the assertion inside `with attempt:` so it retries until the event arrives.
  ```python
  async for attempt in retry_asserts(max_attempts=5, delay=0.5):
      with attempt:
          callback.assert_called_once_with(flow_run_id)
  ```
- **Retrying HTTP requests** (`hosted_api_client` tests): SQLite "database is locked" 503 errors can occur due to concurrent access. Retry the HTTP request inside the loop; keep the result assertions *outside* so a wrong result is never masked.

## Related

- `src/prefect/testing/` → Test utilities shipped with the SDK
- `integration-tests/` → End-to-end tests requiring a running server
- `ui-v2/e2e/` → Playwright UI tests (see ui-v2/e2e/AGENTS.md)
