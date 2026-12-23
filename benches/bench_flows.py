"""
TODO: Add benches for higher number of tasks; blocked by engine deadlocks in CI.
"""

from typing import TYPE_CHECKING

import anyio
import pytest

from prefect import flow, task

if TYPE_CHECKING:
    from pytest_benchmark.fixture import BenchmarkFixture


def noop_function():
    pass


async def anoop_function():
    pass


def bench_flow_decorator(benchmark: "BenchmarkFixture"):
    benchmark(flow, noop_function)


@pytest.mark.parametrize("options", [{}, {"timeout_seconds": 10}])
def bench_flow_call(benchmark: "BenchmarkFixture", options):
    noop_flow = flow(**options)(noop_function)
    benchmark(noop_flow)


# CodSpeed simulation mode runs the smallest parameterizations of the
# sequential task/subflow benchmarks below (`num_tasks=10`, `num_flows=5`).
# Larger parameterizations take too long under Valgrind simulation overhead,
# and `bench_async_flow_with_concurrent_subflows` contends on the single
# SQLite server lock, making results noisy. All parameterizations remain
# available for local runs.


@pytest.mark.parametrize("num_tasks", [10, 50, 100])
def bench_flow_with_submitted_tasks(benchmark: "BenchmarkFixture", num_tasks: int):
    test_task = task(noop_function)

    @flow
    def benchmark_flow():
        for _ in range(num_tasks):
            test_task.submit()

    benchmark(benchmark_flow)


@pytest.mark.parametrize("num_tasks", [10, 50, 100, 250])
def bench_flow_with_called_tasks(benchmark: "BenchmarkFixture", num_tasks: int):
    test_task = task(noop_function)

    @flow
    def benchmark_flow():
        for _ in range(num_tasks):
            test_task()

    if num_tasks > 100:
        benchmark.pedantic(benchmark_flow)
    else:
        benchmark(benchmark_flow)


@pytest.mark.parametrize("num_tasks", [10, 50, 100, 250])
def bench_async_flow_with_async_tasks(benchmark: "BenchmarkFixture", num_tasks: int):
    test_task = task(anoop_function)

    @flow
    async def benchmark_flow():
        async with anyio.create_task_group() as tg:
            for _ in range(num_tasks):
                tg.start_soon(test_task)

    if num_tasks > 100:
        benchmark.pedantic(anyio.run, (benchmark_flow,))
    else:
        benchmark(anyio.run, benchmark_flow)


@pytest.mark.parametrize("num_flows", [5, 10, 20])
def bench_flow_with_subflows(benchmark: "BenchmarkFixture", num_flows: int):
    test_flow = flow(noop_function)

    @flow
    def benchmark_flow():
        for _ in range(num_flows):
            test_flow()

    benchmark(benchmark_flow)


@pytest.mark.parametrize("num_flows", [5, 10, 20])
def bench_async_flow_with_sequential_subflows(
    benchmark: "BenchmarkFixture", num_flows: int
):
    test_flow = flow(anoop_function)

    @flow
    async def benchmark_flow():
        for _ in range(num_flows):
            await test_flow()

    benchmark(anyio.run, benchmark_flow)


@pytest.mark.parametrize("num_flows", [5, 10, 20])
def bench_async_flow_with_concurrent_subflows(
    benchmark: "BenchmarkFixture", num_flows: int
):
    test_flow = flow(anoop_function)

    @flow
    async def benchmark_flow():
        async with anyio.create_task_group() as tg:
            for _ in range(num_flows):
                tg.start_soon(test_flow)

    benchmark(anyio.run, benchmark_flow)
