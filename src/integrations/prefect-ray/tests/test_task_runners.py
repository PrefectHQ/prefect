import asyncio
import logging
import os
import random
import subprocess
import sys
import time
import warnings
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import ray
import ray.cluster_utils
from prefect_ray import RayTaskRunner
from prefect_ray import task_runners as ray_task_runners
from prefect_ray.context import remote_options

from prefect import flow, task
from prefect.assets import Asset, materialize
from prefect.client.orchestration import get_client
from prefect.context import get_run_context, hydrated_context
from prefect.futures import as_completed
from prefect.settings import (
    PREFECT_API_URL,
    get_current_settings,
    temporary_settings,
)

try:
    from prefect.settings import PREFECT_CLIENT_CUSTOM_HEADERS
except ImportError:
    PREFECT_CLIENT_CUSTOM_HEADERS = None
from prefect.states import State, StateType
from prefect.testing.fixtures import (  # noqa: F401
    hosted_api_server,
    use_hosted_api_server,
)


@pytest.fixture(scope="session")
def event_loop(request):
    """
    Redefine the event loop to support session/module-scoped fixtures;
    see https://github.com/pytest-dev/pytest-asyncio/issues/68
    When running on Windows we need to use a non-default loop for subprocess support.
    """
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    policy = asyncio.get_event_loop_policy()

    loop = policy.new_event_loop()

    # configure asyncio logging to capture long running tasks
    asyncio_logger = logging.getLogger("asyncio")
    asyncio_logger.setLevel("WARNING")
    asyncio_logger.addHandler(logging.StreamHandler())
    loop.set_debug(True)
    loop.slow_callback_duration = 0.25

    try:
        yield loop
    finally:
        loop.close()


@pytest.fixture
def machine_ray_instance():
    """
    Starts a ray instance for the current machine
    """
    subprocess.run(
        ["ray", "stop", "--force"],
        capture_output=True,
    )

    try:
        subprocess.check_output(
            [
                "ray",
                "start",
                "--head",
                "--include-dashboard",
                "False",
                "--disable-usage-stats",
            ],
            env={**os.environ, "RAY_RUNTIME_ENV_LOCAL_DEV_MODE": "1"},
        )

        # Wait for the Ray head node to be fully ready via `ray status`
        for attempt in range(15):
            result = subprocess.run(
                ["ray", "status"],
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and "1 node" in result.stdout:
                break
            time.sleep(1)
        else:
            pytest.fail(
                f"Ray head node did not become ready in time. "
                f"Last status output: {result.stdout} {result.stderr}"
            )

        # Verify the client server (port 10001) accepts connections with
        # exponential backoff
        address = "ray://127.0.0.1:10001"
        last_error = None
        for attempt in range(5):
            try:
                ray.init(address)
                ray.shutdown()
                break
            except Exception as exc:
                last_error = exc
                time.sleep(2**attempt)
        else:
            pytest.fail(
                f"Ray client server not accepting connections after retries. "
                f"Last error: {last_error}"
            )

        yield address
    except subprocess.CalledProcessError as exc:
        pytest.fail(f"Failed to start ray: {exc.stderr or exc}")
    finally:
        subprocess.run(
            ["ray", "stop", "--force"],
            capture_output=True,
        )


@pytest.fixture
def ray_task_runner_with_existing_cluster(
    machine_ray_instance,
    use_hosted_api_server,  # noqa: F811
    hosted_api_server,  # noqa: F811
):
    """
    Generate a ray task runner that's connected to a ray instance running in a separate
    process.

    This tests connection via `ray://` which is a client-based connection.
    """
    yield RayTaskRunner(
        address=machine_ray_instance,
        init_kwargs={
            "runtime_env": {"env_vars": {"RAY_RUNTIME_ENV_LOCAL_DEV_MODE": "1"}}
        },
    )


@pytest.fixture
def default_ray_task_runner():
    with warnings.catch_warnings():
        # Ray does not properly close resources and we do not want their warnings to
        # bubble into our test suite
        # https://github.com/ray-project/ray/pull/22419
        warnings.simplefilter("ignore", ResourceWarning)

        yield RayTaskRunner(
            init_kwargs={"runtime_env": {"RAY_RUNTIME_ENV_LOCAL_DEV_MODE": "1"}}
        )


@pytest.fixture
def inprocess_ray_cluster():
    """
    Starts a ray cluster in-process
    """
    cluster = ray.cluster_utils.Cluster(initialize_head=True)
    try:
        cluster.add_node()  # We need to add a second node for parallelism
        yield cluster
    finally:
        cluster.shutdown()


@pytest.fixture
def ray_task_runner_with_inprocess_cluster(
    inprocess_ray_cluster,
    use_hosted_api_server,  # noqa: F811
    hosted_api_server,  # noqa: F811
):
    """
    Generate a ray task runner that's connected to an in-process cluster.

    This tests connection via 'localhost' which is not a client-based connection.
    """

    yield RayTaskRunner(
        address=inprocess_ray_cluster.address,
    )


@pytest.fixture
def ray_task_runner_with_temporary_cluster(
    use_hosted_api_server,  # noqa: F811
    hosted_api_server,  # noqa: F811
):
    """
    Generate a ray task runner that creates a temporary cluster.

    This tests connection via 'localhost' which is not a client-based connection.
    """

    yield RayTaskRunner()


task_runner_setups = [
    default_ray_task_runner,
    ray_task_runner_with_inprocess_cluster,
    ray_task_runner_with_temporary_cluster,
    ray_task_runner_with_existing_cluster,
]


class TestRayTaskRunner:
    @pytest.fixture(params=task_runner_setups)
    def task_runner(self, request):
        fixture_name = request.param._fixture_function.__name__
        yield request.getfixturevalue(fixture_name)

    @pytest.fixture
    def tmp_file(self, tmp_path):
        file_path = tmp_path / "canary.txt"
        file_path.touch()
        return file_path

    async def test_duplicate(self, task_runner):
        new = task_runner.duplicate()
        assert new == task_runner
        assert new is not task_runner

    async def test_successful_flow_run(self, task_runner):
        @task
        def task_a():
            return "a"

        @task
        def task_b():
            return "b"

        @task
        def task_c(b):
            return b + "c"

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(b)
            return a, b, c

        a, b, c = test_flow()
        assert await a.result() == "a"
        assert await b.result() == "b"
        assert await c.result() == "bc"

    async def test_failing_flow_run(self, task_runner):
        @task
        def task_a():
            raise RuntimeError("This task fails!")

        @task
        def task_b():
            raise ValueError("This task fails and passes data downstream!")

        @task
        def task_c(b):
            # This task attempts to use the upstream data and should fail too
            return b + "c"

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(b)
            d = task_c.submit(c)

            return a, b, c, d

        state = test_flow(return_state=True)

        assert state.is_failed()
        result = await state.result(raise_on_failure=False)
        a, b, c, d = result
        with pytest.raises(RuntimeError, match="This task fails!"):
            await a.result()
        with pytest.raises(
            ValueError, match="This task fails and passes data downstream"
        ):
            await b.result()

        assert c.is_pending()
        assert c.name == "NotReady"
        assert (
            f"Upstream task run '{b.state_details.task_run_id}' did not reach a"
            " 'COMPLETED' state" in c.message
        )

        assert d.is_pending()
        assert d.name == "NotReady"
        assert (
            f"Upstream task run '{c.state_details.task_run_id}' did not reach a"
            " 'COMPLETED' state" in d.message
        )

    async def test_async_tasks(self, task_runner):
        @task
        async def task_a():
            return "a"

        @task
        async def task_b():
            return "b"

        @task
        async def task_c(b):
            return b + "c"

        @flow(version="test", task_runner=task_runner)
        async def test_flow():
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(b)
            return a, b, c

        a, b, c = await test_flow()
        assert await a.result() == "a"
        assert await b.result() == "b"
        assert await c.result() == "bc"

    async def test_submit_and_wait(self, task_runner):
        @task
        async def task_a():
            return "a"

        async def fake_orchestrate_task_run(example_kwarg):
            return State(
                type=StateType.COMPLETED,
                data=example_kwarg,
            )

        with task_runner:
            future = task_runner.submit(task_a, parameters={}, wait_for=[])
            future.wait()
            state = future.state
            assert await state.result() == "a"

    async def test_async_task_timeout(self, task_runner):
        @task(timeout_seconds=0.1)
        async def my_timeout_task():
            await asyncio.sleep(2)
            return 42

        @task
        async def my_dependent_task(task_res):
            return 1764

        @task
        async def my_independent_task():
            return 74088

        @flow(version="test", task_runner=task_runner)
        async def test_flow():
            a = my_timeout_task.submit()
            b = my_dependent_task.submit(a)
            c = my_independent_task.submit()

            return a, b, c

        state = await test_flow(return_state=True)

        assert state.is_failed()
        ax, bx, cx = await state.result(raise_on_failure=False)
        assert ax.type == StateType.FAILED
        assert bx.type == StateType.PENDING
        assert cx.type == StateType.COMPLETED

    async def test_sync_task_timeout(self, task_runner):
        @task(timeout_seconds=1)
        def my_timeout_task():
            time.sleep(2)
            return 42

        @task
        def my_dependent_task(task_res):
            return 1764

        @task
        def my_independent_task():
            return 74088

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            a = my_timeout_task.submit()
            b = my_dependent_task.submit(a)
            c = my_independent_task.submit()

            return a, b, c

        state = test_flow(return_state=True)

        assert state.is_failed()
        ax, bx, cx = await state.result(raise_on_failure=False)
        assert ax.type == StateType.FAILED
        assert bx.type == StateType.PENDING
        assert cx.type == StateType.COMPLETED

    def test_as_completed_yields_correct_order(self, task_runner):
        @task
        def task_a(seconds):
            time.sleep(seconds)
            return seconds

        timings = [1, 5, 10]

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            done_futures = []
            futures = [task_a.submit(seconds) for seconds in reversed(timings)]
            for future in as_completed(futures=futures):
                done_futures.append(future.result())
            assert done_futures[-1] == timings[-1]

        test_flow()

    def get_sleep_time(self) -> float:
        """
        Return an amount of time to sleep for concurrency tests.
        The RayTaskRunner is prone to flaking on concurrency tests.
        """
        return 5.0

    async def test_wait_captures_exceptions_as_crashed_state(self, task_runner):
        """
        Ray wraps the exception, interrupts will result in "Cancelled" tasks
        or "Killed" workers while normal errors will result in a "RayTaskError".
        We care more about the crash detection and
        lack of re-raise here than the equality of the exception.
        """

        @task
        async def task_a():
            raise KeyboardInterrupt()

        with task_runner:
            future = task_runner.submit(
                task=task_a,
                parameters={},
                wait_for=[],
            )

            future.wait()
            state = future.state
            assert state is not None, "wait timed out"
            assert isinstance(state, State), "wait should return a state"
            assert state.name == "Crashed"

    def test_flow_and_subflow_both_with_task_runner(self, task_runner, tmp_file):
        @task
        def some_task(text):
            tmp_file.write_text(text)

        @flow(task_runner=RayTaskRunner())
        def subflow():
            a = some_task.submit("a")
            b = some_task.submit("b")
            c = some_task.submit("c")
            return a, b, c

        @flow(task_runner=task_runner)
        def base_flow():
            subflow()
            time.sleep(self.get_sleep_time())
            d = some_task.submit("d")
            return d

        base_flow()
        assert tmp_file.read_text() == "d"

    def test_exit_does_not_shutdown_pre_existing_ray(self):
        """Regression test: __exit__ must not shut down a Ray cluster that was
        already running before the task runner entered."""
        ray.init(ignore_reinit_error=True)
        try:
            runner = RayTaskRunner()
            with runner:
                assert ray.is_initialized()
            # Ray should still be running after the task runner exits
            assert ray.is_initialized()
        finally:
            ray.shutdown()

    def test_exit_shuts_down_ray_it_started(self):
        """When the task runner itself starts Ray, __exit__ should shut it down."""
        if ray.is_initialized():
            ray.shutdown()
        runner = RayTaskRunner()
        with runner:
            assert ray.is_initialized()
        assert not ray.is_initialized()

    def test_ray_options(self):
        @task
        def process(x):
            return x + 1

        @flow(task_runner=RayTaskRunner())
        def my_flow():
            # equivalent to setting @ray.remote(max_calls=1)
            with remote_options(max_calls=1):
                process.submit(42)

        my_flow()

    def test_dependencies(self):
        @task
        def a():
            time.sleep(self.get_sleep_time())

        b = c = d = e = a

        @flow(task_runner=RayTaskRunner())
        def flow_with_dependent_tasks():
            for _ in range(3):
                a_future = a.submit(wait_for=[])
                b_future = b.submit(wait_for=[a_future])

                c.submit(wait_for=[b_future])
                d.submit(wait_for=[b_future])
                e.submit(wait_for=[b_future])

        flow_with_dependent_tasks()

    def test_can_run_many_tasks_without_crashing(self, task_runner):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/15539
        """

        @task
        def random_integer(range_from: int = 0, range_to: int = 100) -> int:
            """Task that returns a random integer."""

            random_int = random.randint(range_from, range_to)

            return random_int

        @flow(task_runner=task_runner)
        def add_random_integers(number_tasks: int = 50) -> int:
            """Flow that submits some random_integer tasks and returns the sum of the results."""

            futures = []
            for _ in range(number_tasks):
                futures.append(random_integer.submit())

            sum = 0
            for future in futures:
                sum += future.result()

            return sum

        assert add_random_integers() > 0

    async def test_assets_with_task_runner(self, task_runner):
        upstream = Asset(key="s3://data/dask_raw")
        downstream = Asset(key="s3://data/dask_processed")

        @materialize(upstream)
        async def extract():
            return {"rows": 50}

        @materialize(downstream)
        async def load(d):
            return {"rows": d["rows"] * 2}

        @flow(version="test", task_runner=task_runner)
        async def pipeline():
            run_context = get_run_context()
            raw_data = extract.submit()
            processed = load.submit(raw_data)
            processed.wait()
            return run_context.flow_run.id

        flow_run_id = await pipeline()

        async with get_client() as client:
            for i in range(5):
                response = await client._client.post(
                    "/events/filter",
                    json={
                        "filter": {
                            "event": {"prefix": ["prefect.asset."]},
                            "related": {"id": [f"prefect.flow-run.{flow_run_id}"]},
                        },
                    },
                )
                response.raise_for_status()
                data = response.json()
                asset_events = data.get("events", [])
                if len(asset_events) >= 3:
                    break
                # give a little more time for
                # server to process events
                await asyncio.sleep(2)
            else:
                raise RuntimeError("Unable to get any events from server!")

        assert len(asset_events) == 3

        upstream_events = [
            e
            for e in asset_events
            if e.get("resource", {}).get("prefect.resource.id") == upstream.key
        ]
        downstream_events = [
            e
            for e in asset_events
            if e.get("resource", {}).get("prefect.resource.id") == downstream.key
        ]

        # Should have 2 events for upstream (1 materialization, 1 reference)
        assert len(upstream_events) == 2
        assert len(downstream_events) == 1

        # Separate upstream events by type
        upstream_mat_events = [
            e
            for e in upstream_events
            if e["event"] == "prefect.asset.materialization.succeeded"
        ]
        upstream_ref_events = [
            e for e in upstream_events if e["event"] == "prefect.asset.referenced"
        ]

        assert len(upstream_mat_events) == 1
        assert len(upstream_ref_events) == 1

        upstream_mat_event = upstream_mat_events[0]
        upstream_ref_event = upstream_ref_events[0]
        downstream_event = downstream_events[0]

        # confirm upstream materialization event
        assert upstream_mat_event["event"] == "prefect.asset.materialization.succeeded"
        assert upstream_mat_event["resource"]["prefect.resource.id"] == upstream.key

        # confirm upstream reference event
        assert upstream_ref_event["event"] == "prefect.asset.referenced"
        assert upstream_ref_event["resource"]["prefect.resource.id"] == upstream.key

        # confirm downstream events
        assert downstream_event["event"] == "prefect.asset.materialization.succeeded"
        assert downstream_event["resource"]["prefect.resource.id"] == downstream.key
        related_assets = [
            r
            for r in downstream_event["related"]
            if r.get("prefect.resource.role") == "asset"
        ]
        assert len(related_assets) == 1
        assert related_assets[0]["prefect.resource.id"] == upstream.key


class TestRuntimeEnvSettingsPropagation:
    def _submit_and_capture_context(
        self, runner: RayTaskRunner, monkeypatch, *, owns_ray: bool = True
    ) -> dict:
        captured: dict = {}

        def fake_remote(*args, **kwargs):
            def build_handle(fn):
                handle = MagicMock()

                def options(**opt_kwargs):
                    opt_handle = MagicMock()

                    def remote_call(*r_args, **r_kwargs):
                        captured.update(r_kwargs["context"])
                        return MagicMock()

                    opt_handle.remote = remote_call
                    return opt_handle

                handle.options = options
                return handle

            if len(args) == 1 and callable(args[0]) and not kwargs:
                return build_handle(args[0])
            return build_handle

        fake_ray = MagicMock()
        fake_ray.remote = fake_remote
        fake_ray.ObjectRef = type("FakeObjectRef", (), {})
        monkeypatch.setattr(ray_task_runners, "ray", fake_ray)

        @task
        def sample_task():
            return 1

        runner._started = True
        runner._owns_ray = owns_ray
        runner.submit(sample_task, parameters={})
        return captured

    def test_submit_propagates_runtime_env_prefect_settings(self, monkeypatch):
        driver_url = "http://localhost:4200/api"
        worker_url = "http://host.docker.internal:4200/api"

        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_API_URL": worker_url,
                        "RAY_RUNTIME_ENV_LOCAL_DEV_MODE": "1",
                    }
                }
            },
        )

        with temporary_settings({PREFECT_API_URL: driver_url}):
            captured = self._submit_and_capture_context(runner, monkeypatch)
            # Driver settings remain unchanged.
            assert get_current_settings().api.url == driver_url

        # Hydrating the serialized context on the remote worker yields the configured URL.
        with hydrated_context(captured):
            assert get_current_settings().api.url == worker_url

    def test_submit_remote_options_runtime_env_overrides_init_kwargs(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {"PREFECT_API_URL": "http://init-kwargs:4200/api"}
                }
            },
        )

        with (
            temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}),
            remote_options(
                runtime_env={
                    "env_vars": {"PREFECT_API_URL": "http://per-task:4200/api"}
                }
            ),
        ):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().api.url == "http://per-task:4200/api"

    def test_submit_without_prefect_runtime_env_keeps_driver_settings(
        self, monkeypatch
    ):
        driver_url = "http://localhost:4200/api"
        runner = RayTaskRunner(
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "CUSTOM_VAR": "hello",
                        # Unprefixed setting accessor name must not be treated as a Prefect env var.
                        "debug_mode": "verbose",
                    }
                }
            }
        )

        with temporary_settings({PREFECT_API_URL: driver_url}):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().api.url == driver_url

    def test_submit_decodes_json_encoded_prefect_env_vars(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_FLOWS_DEFAULT_RETRY_DELAY_SECONDS": "[1, 2]",
                    }
                }
            },
        )

        with temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().flows.default_retry_delay_seconds == [1, 2]

    def test_submit_ignores_init_kwargs_when_reusing_existing_ray(self, monkeypatch):
        driver_url = "http://localhost:4200/api"
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_API_URL": "http://ignored-init-kwargs:4200/api"
                    }
                }
            },
        )

        with temporary_settings({PREFECT_API_URL: driver_url}):
            captured = self._submit_and_capture_context(
                runner, monkeypatch, owns_ray=False
            )

        with hydrated_context(captured):
            assert get_current_settings().api.url == driver_url

    @pytest.mark.skipif(
        PREFECT_CLIENT_CUSTOM_HEADERS is None,
        reason="Requires Prefect with PREFECT_CLIENT_CUSTOM_HEADERS",
    )
    def test_submit_replaces_dict_valued_prefect_env_vars(self, monkeypatch):
        driver_headers = {"Authorization": "Bearer driver-secret"}
        empty_override_runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_API_URL": "http://worker:4200/api",
                        "PREFECT_CLIENT_CUSTOM_HEADERS": "{}",
                    }
                }
            },
        )
        replace_override_runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_CLIENT_CUSTOM_HEADERS": '{"X-Worker": "1"}',
                    }
                }
            },
        )

        with temporary_settings(
            {
                PREFECT_API_URL: "http://driver:4200/api",
                PREFECT_CLIENT_CUSTOM_HEADERS: driver_headers,
            }
        ):
            captured_empty = self._submit_and_capture_context(
                empty_override_runner, monkeypatch
            )
            captured_replace = self._submit_and_capture_context(
                replace_override_runner, monkeypatch
            )
            assert get_current_settings().client.custom_headers == driver_headers

        with hydrated_context(captured_empty):
            assert get_current_settings().api.url == "http://worker:4200/api"
            assert get_current_settings().client.custom_headers == {}

        with hydrated_context(captured_replace):
            assert get_current_settings().client.custom_headers == {"X-Worker": "1"}

    def test_submit_preserves_per_task_precedence_across_setting_aliases(
        self, monkeypatch
    ):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_FLOWS_DEFAULT_RETRIES": "1",
                        "PREFECT_FLOW_DEFAULT_RETRIES": "1",
                    }
                }
            },
        )

        with (
            temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}),
            remote_options(
                runtime_env={
                    "env_vars": {"PREFECT_FLOWS_DEFAULT_RETRIES": "3"},
                }
            ),
        ):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().flows.default_retries == 3

    def test_submit_prefers_canonical_over_legacy_alias_within_same_source(
        self, monkeypatch
    ):
        for env_vars in (
            {
                "PREFECT_FLOW_DEFAULT_RETRIES": "1",
                "PREFECT_FLOWS_DEFAULT_RETRIES": "2",
            },
            {
                "PREFECT_FLOWS_DEFAULT_RETRIES": "2",
                "PREFECT_FLOW_DEFAULT_RETRIES": "1",
            },
        ):
            runner = RayTaskRunner(
                address="ray://localhost:10001",
                init_kwargs={"runtime_env": {"env_vars": env_vars}},
            )

            with temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}):
                captured = self._submit_and_capture_context(runner, monkeypatch)

            with hydrated_context(captured):
                assert get_current_settings().flows.default_retries == 2

    def test_submit_preserves_json_text_in_scalar_secret_env_vars(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_SERVER_DATABASE_PASSWORD": '{"pw":"x"}',
                        "PREFECT_API_KEY": '{"token":"abc"}',
                    }
                }
            },
        )

        with temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            settings = get_current_settings()
            assert settings.server.database.password is not None
            assert settings.server.database.password.get_secret_value() == '{"pw":"x"}'
            assert settings.api.key is not None
            assert settings.api.key.get_secret_value() == '{"token":"abc"}'

    def test_submit_defers_home_path_expansion_until_worker_hydration(
        self, monkeypatch
    ):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_HOME": "~/.prefect-ray",
                    }
                }
            },
        )

        monkeypatch.setenv("HOME", "/home/driver")
        with temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        assert captured["settings_context"]["settings"]["home"] == "~/.prefect-ray"

        monkeypatch.setenv("HOME", "/home/ray")
        with hydrated_context(captured):
            settings = get_current_settings()
            assert settings.home == Path("/home/ray/.prefect-ray")
            assert settings.profiles_path == Path(
                "/home/ray/.prefect-ray/profiles.toml"
            )
            assert settings.results.local_storage_path == Path(
                "/home/ray/.prefect-ray/storage"
            )

    def test_submit_matches_env_var_names_case_insensitively(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_CLIENT_MAX_RETRIES": "1",
                    }
                }
            },
        )

        with (
            temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}),
            remote_options(
                runtime_env={
                    "env_vars": {"prefect_client_max_retries": "3"},
                }
            ),
        ):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().client.max_retries == 3

    @pytest.mark.skipif(
        PREFECT_CLIENT_CUSTOM_HEADERS is None,
        reason="Requires Prefect with PREFECT_CLIENT_CUSTOM_HEADERS",
    )
    def test_submit_decodes_only_winning_runtime_env_override(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_CLIENT_CUSTOM_HEADERS": "not-json",
                    }
                }
            },
        )

        with (
            temporary_settings(
                {
                    PREFECT_API_URL: "http://localhost:4200/api",
                    PREFECT_CLIENT_CUSTOM_HEADERS: {"Authorization": "Bearer secret"},
                }
            ),
            remote_options(
                runtime_env={
                    "env_vars": {"PREFECT_CLIENT_CUSTOM_HEADERS": "{}"},
                }
            ),
        ):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().client.custom_headers == {}

    def test_submit_preserves_unset_sibling_settings_for_worker_env(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_CLIENT_RETRY_JITTER_FACTOR": "0.5",
                    }
                }
            },
        )

        with temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        assert captured["settings_context"]["settings"]["client"] == {
            "retry_jitter_factor": "0.5"
        }

        monkeypatch.setenv("PREFECT_CLIENT_MAX_RETRIES", "0")
        with hydrated_context(captured):
            settings = get_current_settings()
            assert settings.client.retry_jitter_factor == 0.5
            assert settings.client.max_retries == 0

    def test_submit_resolves_json_valued_settings_groups(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_CLIENT_MAX_RETRIES": "1",
                    }
                }
            },
        )

        with (
            temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}),
            remote_options(
                runtime_env={
                    "env_vars": {"PREFECT_CLIENT": '{"max_retries": 3}'},
                }
            ),
        ):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().client.max_retries == 3

    def test_submit_replaces_superseded_group_env_var_before_expanding(
        self, monkeypatch
    ):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_CLIENT": '{"max_retries": 0}',
                    }
                }
            },
        )

        with (
            temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}),
            remote_options(
                runtime_env={
                    "env_vars": {
                        "PREFECT_CLIENT": '{"retry_jitter_factor": 0.1}',
                    }
                }
            ),
        ):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        assert captured["settings_context"]["settings"]["client"] == {
            "retry_jitter_factor": 0.1
        }

        monkeypatch.setenv("PREFECT_CLIENT_MAX_RETRIES", "4")
        with hydrated_context(captured):
            settings = get_current_settings()
            assert settings.client.retry_jitter_factor == 0.1
            assert settings.client.max_retries == 4

    def test_submit_matches_prefect_group_json_semantics(self, monkeypatch):
        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_FLOWS": '{"DEFAULT_RETRIES": 3}',
                        "PREFECT_CLIENT": (
                            '{"metrics": {"enabled": false, "ENABLED": true}}'
                        ),
                    }
                }
            },
        )

        with temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            settings = get_current_settings()
            assert settings.flows.default_retries == 0
            if hasattr(settings.client, "metrics"):
                assert settings.client.metrics.enabled is False

    def test_submit_preserves_legacy_experiments_plugins_hoisting(self, monkeypatch):
        if not hasattr(get_current_settings(), "plugins"):
            pytest.skip("Requires Prefect with plugins settings")

        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_PLUGINS_ENABLED": "false",
                    }
                }
            },
        )

        with (
            temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}),
            remote_options(
                runtime_env={
                    "env_vars": {
                        "PREFECT_EXPERIMENTS": '{"plugins": {"enabled": true}}',
                    }
                }
            ),
        ):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        with hydrated_context(captured):
            assert get_current_settings().plugins.enabled is True

    def test_submit_replaces_colliding_nested_group_keys_before_expanding(
        self, monkeypatch
    ):
        if not hasattr(get_current_settings().client, "metrics"):
            pytest.skip("Requires Prefect with client.metrics settings")

        runner = RayTaskRunner(
            address="ray://localhost:10001",
            init_kwargs={
                "runtime_env": {
                    "env_vars": {
                        "PREFECT_CLIENT": (
                            '{"metrics": {"enabled": true}, "METRICS": {"port": 9999}}'
                        ),
                    }
                }
            },
        )

        with temporary_settings({PREFECT_API_URL: "http://localhost:4200/api"}):
            captured = self._submit_and_capture_context(runner, monkeypatch)

        assert captured["settings_context"]["settings"]["client"] == {
            "metrics": {"port": 9999}
        }

        with hydrated_context(captured):
            settings = get_current_settings()
            assert settings.client.metrics.enabled is False
            assert settings.client.metrics.port == 9999
