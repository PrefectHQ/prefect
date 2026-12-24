# Benchmarks

Python benchmarks run in CI via [CodSpeed](https://codspeed.io/) (`.github/workflows/codspeed-benchmarks.yaml`) using `pytest-codspeed` in simulation mode. CLI startup benchmarks run separately via `cli-bench` and `hyperfine` in `.github/workflows/benchmarks.yaml` using `benches/cli-bench.toml`.

## Running Python benchmarks locally

Install the benchmark dependency group:

```bash
uv sync --group benchmark
```

Run benchmarks that do not require a running Prefect server:

```bash
uv run pytest benches/bench_block_schemas.py benches/bench_count_flow_runs.py --codspeed -vv
```

Run a cold-import benchmark (one at a time, overriding `filterwarnings` so pytest does not import `prefect` during startup):

```bash
uv run pytest "benches/bench_import.py::bench_import_module[prefect]" --codspeed -vv -o 'filterwarnings='
```

Run flow and task benchmarks against a running Prefect server:

```bash
PREFECT_API_URL="http://127.0.0.1:4200/api" uv run pytest benches/bench_tasks.py benches/bench_flows.py --codspeed -vv
```

You can also run the suite with `pytest-benchmark` directly via `uv run python -m benches [file] [--<option>=<value>]`.

**WARNING**: Flow and task benchmarks do _not_ start a temporary database by default. Provide a target `PREFECT_API_URL` or database, or your current Prefect profile will be used.
