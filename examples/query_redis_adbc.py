# ---
# title: Query Redis SQL data from a workflow
# description: Use the external Redis ADBC driver in Prefect tasks with task-local connections.
# icon: database
# dependencies: ["prefect", "adbc-driver-redis[dbapi]"]
# cmd: ["python", "examples/query_redis_adbc.py"]
# keywords: ["arrow", "dataframe", "database connectivity", "autocommit"]
# draft: false
# ---
#
# Use the community-maintained [Redis ADBC driver](https://github.com/redis/redis-adbc-driver)
# to query Redis with the Query Engine (Search) from a Prefect 3 flow. This example
# uses custom Python tasks and requires no dedicated Prefect collection.
#
# ## Set up your environment
#
# Run this example from the repository root with:
#
# ```bash
# uv run --with 'adbc-driver-redis[dbapi]' examples/query_redis_adbc.py
# ```
#
# Redis must run separately with Search enabled. Set `REDIS_URI` in your
# environment or secret configuration to a reachable endpoint, such as
# `redis://localhost:6379/0`. Use `rediss://` for verified TLS. Supported driver
# wheels bundle the native library; see
# [driver installation](https://github.com/redis/redis-adbc-driver/blob/main/docs/python-integrations.md#install-and-discover-the-driver)
# for platform requirements and source builds.
# Configure your [Prefect execution environment](/v3/how-to-guides/workflows/write-and-run)
# before running the flow.
#
# ## Query inside a task
#
# Open a separate connection inside each task. Fetch the result before the
# connection and cursor close. Do not pass live connections, cursors, or Arrow
# readers between tasks or processes. Disabling task caching and result
# persistence makes each execution access Redis.

import os

from adbc_driver_redis import dbapi

from prefect import flow, task
from prefect.cache_policies import NO_CACHE


@task(cache_policy=NO_CACHE, persist_result=False)
def query_redis() -> list[dict]:
    """Fetch a small SQL result using a connection owned by this task."""
    with dbapi.connect(os.environ["REDIS_URI"]) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 42 AS answer")
            return cursor.fetch_arrow_table().to_pylist()


# ## Run the flow
#
# Submit the task and wait for its result. The constant query requires no fixture
# tables; it still connects to Redis with Search. For application queries, create,
# ingest, or adopt SQL tables through the driver first. Arbitrary Redis keys do
# not automatically become tables.


@flow(persist_result=False, log_prints=True)
def redis_pipeline() -> list[dict]:
    """Query Redis and log the returned rows."""
    rows = query_redis.submit().result()
    print(rows)
    return rows


if __name__ == "__main__":
    assert redis_pipeline() == [{"answer": 42}]

# ## Adapt the example
#
# For [retries](/v3/how-to-guides/workflows/retries), make write tasks idempotent.
# Redis writes autocommit even if a task fails; retrying an append or INSERT can
# create duplicates. Prefect transaction scopes do not add Redis rollback or
# isolation. For large Arrow results, use your deployment's object storage or
# result persistence design instead of returning every row in memory.
#
# When deploying to workers, install compatible driver/native builds and any TLS
# trust files on every worker. A caller-local library path or `localhost` endpoint
# may not work remotely. This example covers a local flow; configure and validate
# network access and dependencies in your worker environment before deployment.
