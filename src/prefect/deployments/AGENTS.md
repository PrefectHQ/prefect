# Deployments

YAML-driven configuration for packaging, publishing, and triggering flow runs from infrastructure.

## Purpose & Scope

Handles deployment lifecycle: initializing projects, building/pushing deployment artifacts, and triggering remote flow runs. Does NOT manage flow execution itself — that lives in `flow_engine.py` and `task_engine.py`.

## Entry Points & Contracts

- `runner.py` → `deploy()` — programmatic deployment creation from `Flow` objects
- `flow_runs.py` → `run_deployment()` / `arun_deployment()` — trigger a run of an existing deployment
- `base.py` → `initialize_project()` — scaffold `prefect.yaml` in a project directory
- `steps/core.py` → `run_step()` / `run_steps()` — execute lifecycle steps defined in `prefect.yaml`

## Steps System

Steps are YAML entries in `build`, `push`, or `pull` blocks of `prefect.yaml`. Each step maps to a Python function imported at runtime. The `requires` keyword auto-installs missing packages before import.

`prefect deploy` checks all steps before it runs any of them. Steps that are not part of Prefect are checked in a separate process, because an earlier step can change which module a later step imports. Do not import them in the process that runs the steps.

Step outputs are templated into subsequent steps via `{{ step-id.key }}`.

Built-in steps:
- `steps/pull.py` — `git_clone`, `set_working_directory`, `pull_from_remote_storage`
- `steps/utility.py` — `run_shell_script`, `pip_install_requirements`

**Step observer**: `run_steps` does not accept a step completion callback as a parameter by design — inject one via `_observe_step_completion(callback)` context manager from `steps/core.py`. The callback receives `(step, output, cwd_before, cwd_after)` after each step; either CWD arg is `None` when the directory becomes inaccessible (e.g., the step deleted its working directory).

## Entrypoint Formats

`runner.py`'s `from_storage` / `afrom_storage` (and `Flow.from_source`) support two entrypoint formats:
- **File path**: `path/to/file.py:flow_func_name` — detected by presence of `:`
- **Module path**: `my_package.flows.flow_func` — detected by absence of `:`

For module path entrypoints, the storage destination is temporarily prepended to `sys.path` so the module can be imported, then removed in a `finally` block. Any new code that loads flows from module paths must follow this same pattern to avoid polluting `sys.path`.

## Pitfalls

- **Flow source outside cwd**: `RunnerDeployment.from_flow()` computes the entrypoint path with `Path.relative_to(cwd)`. When the flow file is outside the working directory (e.g., on a different drive on Windows, or an absolute path not under cwd), `relative_to()` raises `ValueError` — the code falls back to `os.path.relpath()`, which may produce paths containing `..` components. Infrastructure that expects clean relative paths (no `..`) must handle this case.
- **Windows shell mode**: `run_shell_script` always uses `asyncio.create_subprocess_shell` on Windows (`sys.platform == "win32"`), regardless of the `shell` parameter. This ensures cmd.exe built-ins (`echo`, `dir`, `set`, etc.) work. On non-Windows, `shell=False` (default) uses `create_subprocess_exec` with `shlex.split`.
- **Step ID namespace**: `id` and `requires` are reserved keywords — do not use them as step output keys.
- **Step import side effects**: steps are imported dynamically; packages listed in `requires` are installed into the current environment at execution time. The current prefect version is automatically pinned as a constraint during installation to prevent the running prefect from being overwritten or downgraded. This pin is skipped for local/dev builds (i.e., when `packaging.version.Version(prefect.__version__).local` is truthy).
- **String `image` argument suppresses build/push output.** When `deploy()` / `adeploy()` receives `image` as a plain string, it constructs `DockerImage(stream_progress_to=None)`, silencing all build and push progress. `DockerImage` itself defaults to `sys.stdout`, so users who pass a string get no output. To see build/push progress, pass a `DockerImage` object explicitly: `DockerImage("registry/image:tag", stream_progress_to=sys.stdout)`.
