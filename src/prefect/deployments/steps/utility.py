"""
Utility project steps that are useful for managing a project's deployment lifecycle.

Steps within this module can be used within a `build`, `push`, or `pull` deployment action.

Example:
    Use the `run_shell_script` setp to retrieve the short Git commit hash of the current
        repository and use it as a Docker image tag:
    ```yaml
    build:
        - prefect.deployments.steps.run_shell_script:
            id: get-commit-hash
            script: git rev-parse --short HEAD
            stream_output: false
        - prefect_docker.deployments.steps.build_docker_image:
            requires: prefect-docker
            image_name: my-image
            tag: "{{ get-commit-hash.stdout }}"
            dockerfile: auto
    ```
"""

import ast
import asyncio
import codecs
import importlib
import io
import logging
import os
import shlex
import site
import string
import subprocess
import sys
import sysconfig
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, Dict, Optional

import anyio
from anyio import create_task_group
from anyio.streams.text import TextReceiveStream
from pydantic import TypeAdapter
from typing_extensions import TypedDict

from prefect.deployments.steps.core import _STEP_LOGGER
from prefect.utilities.processutils import (
    get_sys_executable,
    open_process,
    stream_text,
)


def _get_stream_log_fn(
    logger: Any | None,
    method_name: str,
    level: int,
) -> Callable[[str], Any] | None:
    if logger is None:
        return None
    log_fn = getattr(logger, method_name, None)
    if not callable(log_fn):
        return None
    is_enabled_for = getattr(logger, "isEnabledFor", None)
    if callable(is_enabled_for) and not is_enabled_for(level):
        return None
    return log_fn


async def _stream_capture_process_output(
    process,
    stdout_sink: io.StringIO,
    stderr_sink: io.StringIO,
    stream_output: bool = True,
):
    stdout_sinks = [stdout_sink, sys.stdout] if stream_output else [stdout_sink]
    stderr_sinks = [stderr_sink, sys.stderr] if stream_output else [stderr_sink]
    async with create_task_group() as tg:
        tg.start_soon(
            stream_text,
            TextReceiveStream(process.stdout, errors="replace"),
            *stdout_sinks,
        )
        tg.start_soon(
            stream_text,
            TextReceiveStream(process.stderr, errors="replace"),
            *stderr_sinks,
        )


def _emit_log_line(log_fn: Callable[[str], Any], line: str) -> None:
    cleaned = line.rstrip("\r")
    if cleaned.strip():
        log_fn(cleaned)


async def _read_stream(
    stream: asyncio.StreamReader,
    *sinks: IO[str],
    log_fn: Callable[[str], Any] | None = None,
) -> None:
    """Read from an asyncio stream, write to sinks, and optionally emit log lines."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending_parts: list[str] = []
    try:
        while True:
            data = await stream.read(4096)
            if not data:
                break
            text = decoder.decode(data)
            for sink in sinks:
                sink.write(text)
                if hasattr(sink, "flush"):
                    sink.flush()
            if log_fn is not None and text:
                if "\n" in text:
                    lines = text.split("\n")
                    pending_parts.append(lines[0])
                    _emit_log_line(log_fn, "".join(pending_parts))
                    for line in lines[1:-1]:
                        _emit_log_line(log_fn, line)
                    pending_parts = [lines[-1]] if lines[-1] else []
                else:
                    pending_parts.append(text)
    finally:
        trailing = decoder.decode(b"", final=True)
        if trailing:
            for sink in sinks:
                sink.write(trailing)
                if hasattr(sink, "flush"):
                    sink.flush()
            if log_fn is not None:
                pending_parts.append(trailing)

        if log_fn is not None and pending_parts:
            _emit_log_line(log_fn, "".join(pending_parts))


async def _stream_capture_shell_process_output(
    process: asyncio.subprocess.Process,
    stdout_sink: io.StringIO,
    stderr_sink: io.StringIO,
    stream_output: bool = True,
    logger: Any | None = None,
) -> None:
    """Capture output from a shell subprocess (asyncio-based)."""
    stdout_sinks: list[IO[str]] = [stdout_sink]
    stderr_sinks: list[IO[str]] = [stderr_sink]
    stdout_log_fn: Callable[[str], Any] | None = None
    stderr_log_fn: Callable[[str], Any] | None = None

    if stream_output:
        stdout_log_fn = _get_stream_log_fn(logger, "info", logging.INFO)
        if stdout_log_fn is None:
            stdout_sinks.append(sys.stdout)

        stderr_log_fn = _get_stream_log_fn(logger, "error", logging.ERROR)
        if stderr_log_fn is None:
            stderr_sinks.append(sys.stderr)

    tasks = []
    if process.stdout:
        tasks.append(_read_stream(process.stdout, *stdout_sinks, log_fn=stdout_log_fn))
    if process.stderr:
        tasks.append(_read_stream(process.stderr, *stderr_sinks, log_fn=stderr_log_fn))

    await asyncio.gather(*tasks)


class RunShellScriptResult(TypedDict):
    """
    The result of a `run_shell_script` step.

    Attributes:
        stdout: The captured standard output of the script.
        stderr: The captured standard error of the script.
    """

    stdout: str
    stderr: str


async def run_shell_script(
    script: str,
    directory: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    stream_output: bool = True,
    expand_env_vars: bool = False,
    shell: bool = False,
) -> RunShellScriptResult:
    """
    Runs one or more shell commands in a subprocess. Returns the standard
    output and standard error of the script.

    Args:
        script: The script to run
        directory: The directory to run the script in. Defaults to the current
            working directory.
        env: A dictionary of environment variables to set for the script
        stream_output: Whether to stream the output of the script to the
            active deployment step logger (when running via `run_steps` with a
            logger enabled for the stream's level) or to `sys.stdout`/`sys.stderr`
        expand_env_vars: Whether to expand environment variables in the script
            before running it
        shell: Whether to run the command through the system shell.
            When True, shell operators like pipes (|), redirects (>),
            and logical operators (&&, ||) are supported. Only set this
            to True when you need shell features, as it has security
            implications similar to subprocess.run(shell=True).

    Returns:
        A dictionary with the keys `stdout` and `stderr` containing the output
            of the script

    Examples:
        Retrieve the short Git commit hash of the current repository to use as
            a Docker image tag:
        ```yaml
        build:
            - prefect.deployments.steps.run_shell_script:
                id: get-commit-hash
                script: git rev-parse --short HEAD
                stream_output: false
            - prefect_docker.deployments.steps.build_docker_image:
                requires: prefect-docker
                image_name: my-image
                tag: "{{ get-commit-hash.stdout }}"
                dockerfile: auto
        ```

        Run a multi-line shell script:
        ```yaml
        build:
            - prefect.deployments.steps.run_shell_script:
                script: |
                    echo "Hello"
                    echo "World"
        ```

        Run a shell script with environment variables:
        ```yaml
        build:
            - prefect.deployments.steps.run_shell_script:
                script: echo "Hello $NAME"
                env:
                    NAME: World
        ```

        Run a shell script with environment variables expanded
            from the current environment:
        ```yaml
        pull:
            - prefect.deployments.steps.run_shell_script:
                script: |
                    echo "User: $USER"
                    echo "Home Directory: $HOME"
                stream_output: true
                expand_env_vars: true
        ```

        Run a shell script in a specific directory:
        ```yaml
        build:
            - prefect.deployments.steps.run_shell_script:
                script: echo "Hello"
                directory: /path/to/directory
        ```

        Run a script stored in a file:
        ```yaml
        build:
            - prefect.deployments.steps.run_shell_script:
                script: "bash path/to/script.sh"
        ```

        Run a command that uses shell operators like pipes:
        ```yaml
        push:
            - prefect.deployments.steps.run_shell_script:
                script: echo "hello world" | tr '[:lower:]' '[:upper:]'
                shell: true
        ```
    """
    # Templated step inputs can be strings, including the truthy string "false".
    boolean = TypeAdapter(bool)
    shell = boolean.validate_python(shell)
    expand_env_vars = boolean.validate_python(expand_env_vars)
    stream_output = boolean.validate_python(stream_output)

    current_env = os.environ.copy()
    current_env.update(env or {})

    commands = script.splitlines()
    stdout_sink = io.StringIO()
    stderr_sink = io.StringIO()
    run_logger = _STEP_LOGGER.get() if stream_output else None

    for command in commands:
        if expand_env_vars:
            # Expand environment variables in command and provided environment
            command = string.Template(command).safe_substitute(current_env)

        # On Windows, always use shell mode so cmd.exe built-ins
        # (echo, dir, set, type, etc.) work without requiring shell=True.
        use_shell = shell or sys.platform == "win32"

        if use_shell:
            command = command.strip()
            if not command:
                continue
            process = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=directory,
                env=current_env,
            )
        else:
            split_command = shlex.split(command)
            if not split_command:
                continue
            process = await asyncio.create_subprocess_exec(
                *split_command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=directory,
                env=current_env,
            )

        try:
            await _stream_capture_shell_process_output(
                process,
                stdout_sink=stdout_sink,
                stderr_sink=stderr_sink,
                stream_output=stream_output,
                logger=run_logger,
            )
            await process.wait()
        except BaseException:
            with anyio.CancelScope(shield=True):
                process.kill()
                await process.wait()
            raise

        if process.returncode != 0:
            raise RuntimeError(
                f"`run_shell_script` failed with error code {process.returncode}:"
                f" {stderr_sink.getvalue()}"
            )

    return {
        "stdout": stdout_sink.getvalue().strip(),
        "stderr": stderr_sink.getvalue().strip(),
    }


def _get_site_directories() -> list[str]:
    candidates = list(site.getsitepackages())
    if site.ENABLE_USER_SITE and (user_site := site.getusersitepackages()):
        candidates.append(user_site)
    candidates.extend(
        path for key in ("purelib", "platlib") if (path := sysconfig.get_path(key))
    )

    directories: dict[str, str] = {}
    for directory in candidates:
        directories.setdefault(os.path.normcase(os.path.abspath(directory)), directory)
    return list(directories.values())


def _parse_pth_entries(
    site_dir: str, content: bytes
) -> tuple[set[str], dict[str, bytes]]:
    paths: set[str] = set()
    local_modules: dict[str, bytes] = {}
    for raw_line in content.decode("utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("import ", "import\t")):
            try:
                tree = ast.parse(line)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        helper_path = Path(
                            site_dir, *alias.name.split(".")
                        ).with_suffix(".py")
                        try:
                            if helper_path.is_file():
                                local_modules[alias.name] = helper_path.read_bytes()
                        except OSError:
                            continue
        else:
            paths.add(os.path.normcase(os.path.abspath(os.path.join(site_dir, line))))
    return paths, local_modules


def _snapshot_site_pth_files(
    site_dirs: list[str],
) -> dict[str, dict[str, tuple[bytes, set[str], dict[str, bytes]]]]:
    snapshot: dict[str, dict[str, tuple[bytes, set[str], dict[str, bytes]]]] = {}
    for site_dir in site_dirs:
        if not os.path.isdir(site_dir):
            continue
        pth_files: dict[str, tuple[bytes, set[str], dict[str, bytes]]] = {}
        try:
            with os.scandir(site_dir) as entries:
                for entry in entries:
                    if (
                        not entry.name.endswith(".pth")
                        or entry.name.startswith(".")
                        or not entry.is_file()
                    ):
                        continue
                    try:
                        content = Path(entry.path).read_bytes()
                    except OSError:
                        continue
                    paths, local_modules = _parse_pth_entries(site_dir, content)
                    pth_files[entry.name] = (content, paths, local_modules)
        except OSError:
            pass
        snapshot[site_dir] = pth_files
    return snapshot


def _retract_pth_entries(stale_paths: set[str], stale_modules: set[str]) -> None:
    if stale_paths:
        sys.path[:] = [
            entry
            for entry in sys.path
            if not entry or os.path.normcase(os.path.abspath(entry)) not in stale_paths
        ]
        for cached in list(sys.path_importer_cache):
            if cached and os.path.normcase(os.path.abspath(cached)) in stale_paths:
                sys.path_importer_cache.pop(cached, None)

    if stale_modules:
        sys.meta_path[:] = [
            finder
            for finder in sys.meta_path
            if getattr(finder, "__module__", None) not in stale_modules
            and getattr(type(finder), "__module__", None) not in stale_modules
        ]
        for module_name in stale_modules:
            sys.modules.pop(module_name, None)


def _refresh_import_state(
    site_dirs: list[str],
    before: dict[str, dict[str, tuple[bytes, set[str], dict[str, bytes]]]],
) -> None:
    importlib.invalidate_caches()
    after = _snapshot_site_pth_files(site_dirs)

    for site_dir in site_dirs:
        if site_dir not in after:
            continue
        if site_dir not in before:
            site.addsitedir(site_dir)
            continue

        before_files = before[site_dir]
        after_files = after[site_dir]

        stale_paths: set[str] = set()
        stale_modules: set[str] = set()
        for name, before_entry in before_files.items():
            if after_files.get(name) != before_entry:
                stale_paths.update(before_entry[1])
                stale_modules.update(before_entry[2])

        if stale_paths or stale_modules:
            active_paths = {
                path for _, paths, _ in after_files.values() for path in paths
            }
            unchanged_modules = {
                mod
                for name, entry in after_files.items()
                if before_files.get(name) == entry
                for mod in entry[2]
            }
            _retract_pth_entries(
                stale_paths - active_paths, stale_modules - unchanged_modules
            )

        for name in sorted(after_files):
            if before_files.get(name) != after_files[name]:
                site.addpackage(site_dir, name, None)

    importlib.invalidate_caches()


async def pip_install_requirements(
    directory: Optional[str] = None,
    requirements_file: str = "requirements.txt",
    stream_output: bool = True,
) -> dict[str, Any]:
    """
    Installs dependencies from a requirements.txt file.

    Args:
        requirements_file: The requirements.txt to use for installation.
        directory: The directory the requirements.txt file is in. Defaults to
            the current working directory.
        stream_output: Whether to stream the output from pip install should be
            streamed to the console

    Returns:
        A dictionary with the keys `stdout` and `stderr` containing the output
            the `pip install` command

    Raises:
        subprocess.CalledProcessError: if the pip install command fails for any reason

    Example:
        ```yaml
        pull:
            - prefect.deployments.steps.git_clone:
                id: clone-step
                repository: https://github.com/org/repo.git
            - prefect.deployments.steps.pip_install_requirements:
                directory: {{ clone-step.directory }}
                requirements_file: requirements.txt
                stream_output: False
        ```
    """
    stdout_sink = io.StringIO()
    stderr_sink = io.StringIO()
    site_dirs = _get_site_directories()
    pth_files_before = _snapshot_site_pth_files(site_dirs)

    async with open_process(
        [get_sys_executable(), "-m", "pip", "install", "-r", requirements_file],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=directory,
    ) as process:
        await _stream_capture_process_output(
            process,
            stdout_sink=stdout_sink,
            stderr_sink=stderr_sink,
            stream_output=stream_output,
        )
        await process.wait()

        if process.returncode != 0:
            raise RuntimeError(
                f"pip_install_requirements failed with error code {process.returncode}:"
                f" {stderr_sink.getvalue()}"
            )

    _refresh_import_state(site_dirs, pth_files_before)

    return {
        "stdout": stdout_sink.getvalue().strip(),
        "stderr": stderr_sink.getvalue().strip(),
    }
