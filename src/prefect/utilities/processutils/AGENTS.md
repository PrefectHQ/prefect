# processutils

Subprocess execution, output streaming, command serialization, and signal forwarding.

## Purpose & Scope

Cross-platform subprocess primitives used by workers, runners, bundle execution, and the CLI. Handles process launch (`run_process`), output consumption (`consume_process_output`, `stream_text`), and platform-neutral command serialization (`command_to_string`, `command_from_string`).

## Entry Points

- `sanitize_subprocess_env(env, *, remove_from=None) -> dict[str, str]` — strip `None` values from an env mapping before passing to subprocess launch APIs; `None` means "omit this key", which `subprocess` and `anyio.open_process` do not accept. Pass `remove_from=os.environ` to also **delete** those `None`-keyed entries from an existing mapping — used by runners/starters to clear inherited env vars (e.g., `PREFECT__DEPLOYMENT_NAME`) before setting the correct value for the child process.
- `run_process(command, ...)` — async subprocess runner with output streaming and signal forwarding.
- `consume_process_output(process, stdout_sink, stderr_sink)` — drain a running process's streams into writers.
- `stream_text(source, *sinks)` — fan out a text stream to multiple sinks.
- `command_to_string(command: list[str]) -> str` / `command_from_string(s: str) -> list[str]` — platform-neutral serialize/deserialize of command arrays for storage and cross-platform bundles.
- `get_sys_executable() -> str` — `sys.executable` with platform-appropriate handling (see pitfalls).

## Pitfalls

- **Non-UTF-8 subprocess output is silently replaced.** `consume_process_output` and `stream_text` (via `TextReceiveStream(errors="replace")`) replace invalid bytes with the Unicode replacement character `\ufffd` rather than raising. If captured output contains `\ufffd`, the subprocess emitted bytes that were not valid UTF-8.
- **Unwritable stdio sinks are dropped on `EINVAL`/`EBADF`.** `stream_text` stops writing to `sys.stdout`/`sys.stderr`/`sys.__stdout__`/`sys.__stderr__` (including the stdio pair snapshotted by `run_process(..., stream_output=True)`) if `write()` or `flush()` raises `OSError` with `errno.EINVAL` or `errno.EBADF`, while continuing to drain the subprocess pipe and write to any other sinks. Non-stdio sinks and other `OSError` errnos still raise.
- **`command_to_string` always uses POSIX quoting (`shlex.join`), even on Windows.** This is intentional for platform-neutral storage — bundle commands are serialized by one platform and may be deserialized by another. `command_from_string` uses a dual-path approach: if the string was POSIX-serialized by Prefect (round-trips cleanly through `shlex.split`/`shlex.join`), it uses POSIX parsing; otherwise it falls back to native Windows command-line parsing (`CommandLineToArgvW`). Do not use `" ".join(command)` or `shlex.split(command)` directly when working with stored Prefect commands — use these helpers instead.
- **`get_sys_executable()` no longer quotes the Python path on Windows.** It previously returned `'"path/to/python"'` (with embedded quotes) on Windows; now it returns the raw path. Code relying on the old quoted form (e.g., joining into a shell string) will break — use `subprocess.list2cmdline` or `command_to_string` for shell-safe serialization instead.
