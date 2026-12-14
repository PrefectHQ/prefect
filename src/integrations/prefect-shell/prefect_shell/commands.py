"""Tasks for interacting with shell commands"""

from __future__ import annotations

import asyncio
import codecs
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
from bisect import bisect_left
from contextlib import AsyncExitStack, ExitStack, contextmanager
from contextvars import copy_context
from typing import IO, Any, AsyncIterator, Generator, Optional, Union

import anyio
from anyio.abc import ByteReceiveStream, Process
from anyio.streams.text import TextReceiveStream
from pydantic import DirectoryPath, Field, PrivateAttr

from prefect import task
from prefect._internal.compatibility.async_dispatch import async_dispatch
from prefect.blocks.abstract import JobBlock, JobRun
from prefect.logging import get_run_logger
from prefect.utilities.processutils import open_process

_SHELL_TERMINATE_GRACE_SECONDS = 5.0
_STDERR_DRAIN_SECONDS = 1.0
# Only the end of stderr goes into the error message of a failed command.
_STDERR_MAX_BYTES = 1_000_000
_DEFAULT_LOG_PREFIX = "PID {pid} {label}:\n"


def _process_isolation_kwargs() -> dict[str, Any]:
    """Kwargs that place the spawned shell in its own process group.

    Isolating the shell in a new session lets us signal the whole process
    tree on cleanup instead of only the shell, so descendants like
    `sleep 9999` don't outlive a cancelled flow run (GH #20979).

    POSIX-only; Windows has a different process model and is not affected
    by the bug this guards against.
    """
    if sys.platform == "win32":
        return {}
    return {"start_new_session": True}


def _signal_process_tree(
    process: Union[Process, subprocess.Popen[bytes]],
    sig: int,
) -> None:
    """Send `sig` to the process and any descendants in its POSIX process group.

    No-op on Windows — the process-group isolation in
    `_process_isolation_kwargs` is POSIX-only, so there is no matching tree
    to signal on Windows. Windows cleanup relies on the direct
    `subprocess.Popen.kill` / `terminate` on the caller side.
    """
    if sys.platform == "win32":
        return

    pid = process.pid
    if not isinstance(pid, int):
        # Includes `None` and mocked processes used in tests.
        return

    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        # Leader already gone; any remaining descendants still share this pgid
        # because we spawned with `start_new_session=True`.
        pgid = pid
    except PermissionError:
        return

    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _close_sync_process_tree(process: subprocess.Popen[bytes]) -> None:
    """Synchronously terminate the process (tree on POSIX) and wait for exit.

    POSIX: signal the process group with SIGTERM regardless of whether the
    shell itself has already exited — detached descendants (e.g. `sleep 120 &`)
    can outlive the shell and still share its process group. If the shell is
    still running, wait up to `_SHELL_TERMINATE_GRACE_SECONDS`, then escalate
    to SIGKILL on the group if it has not exited.

    Windows: `process.kill()` + `process.wait()` if the process is still
    running; no-op otherwise.
    """
    if sys.platform == "win32":
        if process.returncode is None:
            process.kill()
            process.wait()
        return

    _signal_process_tree(process, signal.SIGTERM)
    if process.returncode is None:
        try:
            process.wait(timeout=_SHELL_TERMINATE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            _signal_process_tree(process, signal.SIGKILL)
            process.wait()


def _script_command(shell: str, script_path: str) -> list[str]:
    """Build the command that runs a temporary script file with `shell`.

    Windows PowerShell reads a bare path argument as `-Command` text, so a path
    containing a space (such as a temp dir under `C:\\Users\\Jane Doe`) is split
    into separate words. Invoking the quoted path keeps it whole.
    """
    if shell.lower() == "powershell":
        quoted_path = script_path.replace("'", "''")
        return [shell, "-Command", f"& '{quoted_path}'"]
    return [shell, script_path]


async def _read_complete_lines(stream: ByteReceiveStream) -> AsyncIterator[str]:
    """Read text from `stream` in pieces that each end at a line break.

    A pipe read can stop partway through a line. Holding the unfinished line
    back until the rest of it arrives keeps callers that split each piece into
    lines from cutting that line in two (GH #13080). A held line is yielded on
    its own, so a long line never shares a piece, or the log record made from
    it, with the lines after it. Each piece except a final unterminated line
    ends with a line break.
    """
    unfinished: list[str] = []
    async for text in TextReceiveStream(stream):
        if unfinished:
            end, newline, text = text.partition("\n")
            unfinished.append(end)
            if not newline:
                continue
            yield "".join([*unfinished, newline])
            unfinished.clear()
        complete, newline, rest = text.rpartition("\n")
        if newline:
            yield complete + newline
        if rest:
            unfinished.append(rest)
    if unfinished:
        yield "".join(unfinished)


class _OutputLines:
    """Adds the output lines of one or more streams to `output` as they arrive.

    Each stream ends up with what one `rstrip()` of its whole output would
    give: once the stream is complete, `finish` strips its last non-blank line
    in place and removes the blank lines after it.
    """

    def __init__(self, output: list[str], sep: str) -> None:
        self._output = output
        self._sep = sep
        # Per stream: the index of its last non-blank line and the indices of
        # the blank lines after it.
        self._last_index: dict[str, int] = {}
        self._blank_indices: dict[str, list[int]] = {}

    def add(self, stream: str, piece: str) -> None:
        """Add the lines of a `_read_complete_lines` piece from `stream`."""
        blank_indices = self._blank_indices.setdefault(stream, [])
        for line in piece.removesuffix("\n").removesuffix("\r").split(self._sep):
            if line.strip():
                self._last_index[stream] = len(self._output)
                blank_indices.clear()
            else:
                blank_indices.append(len(self._output))
            self._output.append(line)

    def finish(self, stream: str) -> None:
        """Strip the end of `stream`'s output once it is complete."""
        last_index = self._last_index.pop(stream, None)
        blank_indices = self._blank_indices.pop(stream, [])
        if last_index is not None:
            self._output[last_index] = self._output[last_index].rstrip()
        elif blank_indices:
            # Output of only blank lines strips to one empty line.
            self._output[blank_indices.pop(0)] = ""
        if not blank_indices:
            return
        # Remove the blank lines in one pass, then move the other streams'
        # indices back by the number of removed lines before them.
        removed = set(blank_indices)
        first = blank_indices[0]
        self._output[first:] = [
            self._output[i] for i in range(first, len(self._output)) if i not in removed
        ]
        for other, index in self._last_index.items():
            self._last_index[other] = index - bisect_left(blank_indices, index)
        for indices in self._blank_indices.values():
            indices[:] = [i - bisect_left(blank_indices, i) for i in indices]


@task
async def shell_run_command(
    command: str,
    env: dict[str, str] | None = None,
    helper_command: str | None = None,
    shell: str | None = None,
    extension: str | None = None,
    return_all: bool = False,
    stream_level: int = logging.INFO,
    cwd: str | bytes | os.PathLike[str] | None = None,
) -> list[str] | str:
    """
    Runs arbitrary shell commands.

    Args:
        command: Shell command to be executed; can also be
            provided post-initialization by calling this task instance.
        env: Dictionary of environment variables to use for
            the subprocess; can also be provided at runtime.
        helper_command: String representing a shell command, which
            will be executed prior to the `command` in the same process.
            Can be used to change directories, define helper functions, etc.
            for different commands in a flow.
        shell: Shell to run the command with.
        extension: File extension to be appended to the command to be executed.
        return_all: Whether this task should return all lines of stdout as a list,
            or just the last line as a string.
        stream_level: The logging level of the stream;
            defaults to 20 equivalent to `logging.INFO`.
        cwd: The working directory context the command will be executed within

    Returns:
        If return all, returns all lines as a list; else the last line as a string.

    Example:
        List contents in the current directory.
        ```python
        from prefect import flow
        from prefect_shell import shell_run_command

        @flow
        def example_shell_run_command_flow():
            return shell_run_command(command="ls .", return_all=True)

        example_shell_run_command_flow()
        ```
    """
    logger = get_run_logger()

    current_env = os.environ.copy()
    current_env.update(env or {})

    if shell is None:
        # if shell is not specified:
        # use powershell for windows
        # use bash for other platforms
        shell = "powershell" if sys.platform == "win32" else "bash"

    extension = ".ps1" if shell.lower() == "powershell" else extension

    tmp = tempfile.NamedTemporaryFile(prefix="prefect-", suffix=extension, delete=False)
    try:
        if helper_command:
            tmp.write(helper_command.encode())
            tmp.write(os.linesep.encode())
        tmp.write(command.encode())
        if shell.lower() == "powershell":
            # if powershell, set exit code to that of command
            tmp.write("\r\nExit $LastExitCode".encode())
        tmp.close()

        shell_command = _script_command(shell, tmp.name)

        lines: list[str] = []
        output_lines = _OutputLines(lines, "\n")
        stderr_tail = bytearray()
        stderr_truncated = False
        stderr_complete = False
        async with await anyio.open_process(
            shell_command, env=current_env, cwd=cwd
        ) as process:

            async def read_stderr() -> None:
                nonlocal stderr_truncated, stderr_complete
                async for chunk in process.stderr:
                    stderr_tail.extend(chunk)
                    # Trim only past twice the limit so each byte is moved at
                    # most once.
                    if len(stderr_tail) > 2 * _STDERR_MAX_BYTES:
                        del stderr_tail[:-_STDERR_MAX_BYTES]
                        stderr_truncated = True
                stderr_complete = True

            # Read stderr while the command runs: a command blocked writing to a
            # full stderr pipe never closes stdout or exits.
            stderr_reader = asyncio.create_task(read_stderr())
            try:
                async for text in _read_complete_lines(process.stdout):
                    logger.log(level=stream_level, msg=text)
                    output_lines.add("stdout", text)
                output_lines.finish("stdout")

                await process.wait()
                if process.returncode:
                    # A background process started by the command can keep
                    # stderr open, so don't wait for its end indefinitely.
                    await asyncio.wait([stderr_reader], timeout=_STDERR_DRAIN_SECONDS)
            finally:
                stderr_reader.cancel()
                # Unlike suppressing CancelledError around `await stderr_reader`,
                # this can't swallow a cancellation of the caller.
                await asyncio.wait([stderr_reader])
            reader_error = (
                None if stderr_reader.cancelled() else stderr_reader.exception()
            )

            if process.returncode:
                data = bytes(stderr_tail)
                if len(data) > _STDERR_MAX_BYTES:
                    data = data[-_STDERR_MAX_BYTES:]
                    stderr_truncated = True
                if stderr_truncated:
                    # Don't start inside a multi-byte UTF-8 character.
                    data = data.lstrip(bytes(range(0x80, 0xC0)))
                # Reading can stop at the drain deadline inside a multi-byte
                # UTF-8 character; leave that partial character out. Invalid
                # bytes, including a command's output ending inside a
                # character, become U+FFFD.
                stderr = codecs.getincrementaldecoder("utf-8")(errors="replace").decode(
                    data, final=stderr_complete
                )
                if not stderr and lines:
                    stderr = f"{lines[-1]}\n"
                msg = f"Command failed with exit code {process.returncode}:\n{stderr}"
                raise RuntimeError(msg) from reader_error
            if reader_error is not None:
                raise reader_error
    finally:
        if os.path.exists(tmp.name):
            os.remove(tmp.name)

    line = lines[-1] if lines else ""
    return lines if return_all else line


class ShellProcess(JobRun[list[str]]):
    """
    A class representing a shell process.

    Supports both async (anyio.abc.Process) and sync (subprocess.Popen) processes.
    """

    def __init__(
        self,
        shell_operation: "ShellOperation",
        process: Union[Process, subprocess.Popen[bytes]],
    ):
        self._shell_operation = shell_operation
        self._process = process
        self._output: list[str] = []

    @property
    def pid(self) -> int:
        """
        The PID of the process.

        Returns:
            The PID of the process.
        """
        return self._process.pid

    @property
    def return_code(self) -> int | None:
        """
        The return code of the process.

        Returns:
            The return code of the process, or `None` if the process is still running.
        """
        return self._process.returncode

    def _format_output_log(self, label: str, text: str) -> str:
        prefix = self._shell_operation.log_prefix
        if prefix is None:
            return text
        prefix = (
            prefix.format(pid=self.pid, label=label)
            .replace("\r\n", "\n")
            .replace("\n", os.linesep)
        )
        return prefix + text

    async def _capture_output(
        self, source: Any, output_label: str, output_lines: _OutputLines
    ):
        """
        Capture output from source (async version for anyio Process).
        """
        async for output in _read_complete_lines(source):
            if self._shell_operation.stream_output:
                text = output.removesuffix("\n").removesuffix("\r")
                self.logger.info(self._format_output_log(output_label, text))
            output_lines.add(output_label, output)
        output_lines.finish(output_label)

    def _capture_output_sync(
        self,
        source: IO[bytes],
        output_label: str,
        include_in_output: bool,
    ) -> None:
        """
        Capture output from source (sync version for subprocess pipes).
        """
        for line in iter(source.readline, b""):
            text = line.decode(errors="replace").rstrip()
            if not text:
                continue
            if self._shell_operation.stream_output:
                self.logger.info(self._format_output_log(output_label, text))
            if include_in_output:
                self._output.extend(text.split(os.linesep))

    async def await_for_completion(self) -> None:
        """
        Wait for the shell command to complete after a process is triggered (async version).
        """
        if isinstance(self._process, subprocess.Popen):
            raise RuntimeError(
                "Cannot use async await_for_completion with a sync subprocess.Popen. "
                "Use wait_for_completion instead."
            )

        self.logger.debug(f"Waiting for PID {self.pid} to complete.")

        output_lines = _OutputLines(self._output, os.linesep)
        await asyncio.gather(
            self._capture_output(self._process.stdout, "stream output", output_lines),
            self._capture_output(self._process.stderr, "stderr", output_lines),
        )
        await self._process.wait()

        if self.return_code != 0:
            raise RuntimeError(
                f"PID {self.pid} failed with return code {self.return_code}."
            )
        self.logger.info(
            f"PID {self.pid} completed with return code {self.return_code}."
        )

    @async_dispatch(await_for_completion)
    def wait_for_completion(self) -> None:
        """
        Wait for the shell command to complete after a process is triggered (sync version).
        """
        if not isinstance(self._process, subprocess.Popen):
            raise RuntimeError(
                "Cannot use sync wait_for_completion with an async Process. "
                "Use await_for_completion instead."
            )

        self.logger.debug(f"Waiting for PID {self.pid} to complete.")

        output_threads: list[threading.Thread] = []

        # Each thread needs its own copied Context. Reusing the same Context for
        # both `Context.run(...)` calls raises `RuntimeError` once one thread enters it.
        if self._process.stdout is not None:
            stdout_context = copy_context()
            output_threads.append(
                threading.Thread(
                    target=stdout_context.run,
                    args=(
                        self._capture_output_sync,
                        self._process.stdout,
                        "stream output",
                        True,
                    ),
                    daemon=True,
                )
            )

        if self._process.stderr is not None:
            stderr_context = copy_context()
            output_threads.append(
                threading.Thread(
                    target=stderr_context.run,
                    args=(
                        self._capture_output_sync,
                        self._process.stderr,
                        "stderr",
                        False,
                    ),
                    daemon=True,
                )
            )

        for output_thread in output_threads:
            output_thread.start()

        for output_thread in output_threads:
            output_thread.join()

        self._process.wait()

        if self.return_code != 0:
            raise RuntimeError(
                f"PID {self.pid} failed with return code {self.return_code}."
            )
        self.logger.info(
            f"PID {self.pid} completed with return code {self.return_code}."
        )

    async def afetch_result(self) -> list[str]:
        """
        Retrieve the output of the shell operation (async version).

        Returns:
            The lines output from the shell operation as a list.
        """
        if self._process.returncode is None:
            self.logger.info("Process is still running, result may be incomplete.")
        return self._output

    @async_dispatch(afetch_result)
    def fetch_result(self) -> list[str]:
        """
        Retrieve the output of the shell operation (sync version).

        Returns:
            The lines output from the shell operation as a list.
        """
        if self._process.returncode is None:
            self.logger.info("Process is still running, result may be incomplete.")
        return self._output


class ShellOperation(JobBlock[list[str]]):
    """
    A block representing a shell operation, containing multiple commands.

    For long-lasting operations, use the trigger method and utilize the block as a
    context manager for automatic closure of processes when context is exited.
    If not, manually call the close method to close processes.

    For short-lasting operations, use the run method. Context is automatically managed
    with this method.

    Attributes:
        commands: A list of commands to execute sequentially.
        stream_output: Whether to stream output.
        log_prefix: Template prepended to each streamed output log record.
            Supports `{pid}` and `{label}` placeholders; newlines are written
            as the platform line separator. Set to `None` to log the raw
            output only.
        env: A dictionary of environment variables to set for the shell operation.
        working_dir: The working directory context the commands
            will be executed within.
        shell: The shell to use to execute the commands.
        extension: The extension to use for the temporary file.
            if unset defaults to `.ps1` on Windows and `.sh` on other platforms.

    Examples:
        Load a configured block:
        ```python
        from prefect_shell import ShellOperation

        shell_operation = ShellOperation.load("BLOCK_NAME")
        ```
    """

    _block_type_name = "Shell Operation"
    _logo_url = "https://raw.githubusercontent.com/PrefectHQ/prefect/420d0d6a78bb6df1fc18bcf188fdad43c1d22ea9/assets/block-logos/terminal.png"  # noqa: E501
    _documentation_url = "https://www.prefect.io/docs/integrations/prefect-shell"  # noqa

    commands: list[str] = Field(
        default=..., description="A list of commands to execute sequentially."
    )
    stream_output: bool = Field(default=True, description="Whether to stream output.")
    log_prefix: Optional[str] = Field(
        default=_DEFAULT_LOG_PREFIX,
        title="Log Prefix",
        description=(
            "Template prepended to each streamed output log record. Supports the "
            "`{pid}` and `{label}` placeholders (label is `stream output` for stdout "
            "and `stderr` for stderr); newlines are written as the platform line "
            "separator. Set to `None` to log the raw output only."
        ),
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        title="Environment Variables",
        description="Environment variables to use for the subprocess.",
    )
    working_dir: Optional[DirectoryPath] = Field(
        default=None,
        title="Working Directory",
        description=(
            "The absolute path to the working directory "
            "the command will be executed within."
        ),
    )
    shell: Optional[str] = Field(
        default=None,
        description=(
            "The shell to run the command with; if unset, "
            "defaults to `powershell` on Windows and `bash` on other platforms."
        ),
    )
    extension: Optional[str] = Field(
        default=None,
        description=(
            "The extension to use for the temporary file; if unset, "
            "defaults to `.ps1` on Windows and `.sh` on other platforms."
        ),
    )

    _exit_stack: AsyncExitStack = PrivateAttr(
        default_factory=AsyncExitStack,
    )
    _sync_exit_stack: ExitStack = PrivateAttr(
        default_factory=ExitStack,
    )
    _sync_temp_files: list[str] = PrivateAttr(default_factory=list)

    @contextmanager
    def _prep_trigger_command(self) -> Generator[list[str], None, None]:
        """
        Write the commands to a temporary file, handling all the details of
        creating the file and cleaning it up afterwards. Then, return the command
        to run the temporary file.
        """
        temp_file = None
        try:
            extension = self.extension or (".ps1" if sys.platform == "win32" else ".sh")
            temp_file = tempfile.NamedTemporaryFile(
                prefix="prefect-",
                suffix=extension,
                delete=False,
            )

            joined_commands = os.linesep.join(self.commands)
            self.logger.debug(
                f"Writing the following commands to "
                f"{temp_file.name!r}:{os.linesep}{joined_commands}"
            )
            temp_file.write(joined_commands.encode())

            if self.shell is None and sys.platform == "win32" or extension == ".ps1":
                shell = "powershell"
            elif self.shell is None:
                shell = "bash"
            else:
                shell = self.shell.lower()

            if shell == "powershell":
                # if powershell, set exit code to that of command
                temp_file.write("\r\nExit $LastExitCode".encode())
            temp_file.close()

            trigger_command = _script_command(shell, temp_file.name)
            yield trigger_command
        finally:
            if temp_file is not None and os.path.exists(temp_file.name):
                os.remove(temp_file.name)

    def _compile_kwargs(self, **open_kwargs: dict[str, Any]) -> dict[str, Any]:
        """
        Helper method to compile the kwargs for `open_process` so it's not repeated
        across the run and trigger methods (async version).
        """
        trigger_command = self._exit_stack.enter_context(self._prep_trigger_command())
        input_env = os.environ.copy()
        input_env.update(self.env)
        input_open_kwargs = dict(
            command=trigger_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=input_env,
            cwd=self.working_dir,
            **_process_isolation_kwargs(),
            **open_kwargs,
        )
        return input_open_kwargs

    def _compile_kwargs_sync(self, **open_kwargs: dict[str, Any]) -> dict[str, Any]:
        """
        Helper method to compile the kwargs for `subprocess.Popen` (sync version).
        """
        trigger_command = self._sync_exit_stack.enter_context(
            self._prep_trigger_command()
        )
        input_env = os.environ.copy()
        input_env.update(self.env)
        input_open_kwargs = dict(
            args=trigger_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=input_env,
            cwd=self.working_dir,
            **_process_isolation_kwargs(),
            **open_kwargs,
        )
        return input_open_kwargs

    async def atrigger(self, **open_kwargs: dict[str, Any]) -> ShellProcess:
        """
        Triggers a shell command and returns the shell command run object
        to track the execution of the run (async version). This method is ideal
        for long-lasting shell commands; for short-lasting shell commands, it is
        recommended to use the `run` method instead.

        Args:
            **open_kwargs: Additional keyword arguments to pass to `open_process`.

        Returns:
            A `ShellProcess` object.

        Examples:
            Sleep for 5 seconds and then print "Hello, world!":
            ```python
            from prefect_shell import ShellOperation

            async with ShellOperation(
                commands=["sleep 5", "echo 'Hello, world!'"],
            ) as shell_operation:
                shell_process = await shell_operation.atrigger()
                await shell_process.await_for_completion()
                shell_output = await shell_process.afetch_result()
            ```
        """
        input_open_kwargs = self._compile_kwargs(**open_kwargs)
        process = await self._exit_stack.enter_async_context(
            open_process(**input_open_kwargs)
        )
        # Signal the shell's descendants before `open_process` unwinds, so its
        # `process.terminate()` + `aclose()` cleanup doesn't leave descendants
        # behind. Registered LIFO so it runs before `open_process.__aexit__`.
        self._exit_stack.callback(_signal_process_tree, process, signal.SIGTERM)
        num_commands = len(self.commands)
        self.logger.info(
            f"PID {process.pid} triggered with {num_commands} commands running "
            f"inside the {(self.working_dir or '.')!r} directory."
        )
        return ShellProcess(shell_operation=self, process=process)

    @async_dispatch(atrigger)
    def trigger(self, **open_kwargs: dict[str, Any]) -> ShellProcess:
        """
        Triggers a shell command and returns the shell command run object
        to track the execution of the run (sync version). This method is ideal
        for long-lasting shell commands; for short-lasting shell commands, it is
        recommended to use the `run` method instead.

        Args:
            **open_kwargs: Additional keyword arguments to pass to subprocess.Popen.

        Returns:
            A `ShellProcess` object.

        Examples:
            Sleep for 5 seconds and then print "Hello, world!":
            ```python
            from prefect_shell import ShellOperation

            with ShellOperation(
                commands=["sleep 5", "echo 'Hello, world!'"],
            ) as shell_operation:
                shell_process = shell_operation.trigger()
                shell_process.wait_for_completion()
                shell_output = shell_process.fetch_result()
            ```
        """
        input_open_kwargs = self._compile_kwargs_sync(**open_kwargs)
        process = subprocess.Popen(**input_open_kwargs)
        # Ensure `close()` (and the `__exit__` that calls it) reclaims the
        # subprocess tree instead of leaking it when a user exits the context
        # without `wait_for_completion()`.
        self._sync_exit_stack.callback(_close_sync_process_tree, process)
        num_commands = len(self.commands)
        self.logger.info(
            f"PID {process.pid} triggered with {num_commands} commands running "
            f"inside the {(self.working_dir or '.')!r} directory."
        )
        return ShellProcess(shell_operation=self, process=process)

    async def arun(self, **open_kwargs: dict[str, Any]) -> list[str]:
        """
        Runs a shell command (async version), but unlike the trigger method,
        additionally waits and fetches the result directly, automatically managing
        the context. This method is ideal for short-lasting shell commands;
        for long-lasting shell commands, it is
        recommended to use the `trigger` method instead.

        Args:
            **open_kwargs: Additional keyword arguments to pass to `open_process`.

        Returns:
            The lines output from the shell command as a list.

        Examples:
            Sleep for 5 seconds and then print "Hello, world!":
            ```python
            from prefect_shell import ShellOperation

            shell_output = await ShellOperation(
                commands=["sleep 5", "echo 'Hello, world!'"]
            ).arun()
            ```
        """
        input_open_kwargs = self._compile_kwargs(**open_kwargs)
        async with open_process(**input_open_kwargs) as process:
            try:
                shell_process = ShellProcess(shell_operation=self, process=process)
                num_commands = len(self.commands)
                self.logger.info(
                    f"PID {process.pid} triggered with {num_commands} commands running "
                    f"inside the {(self.working_dir or '.')!r} directory."
                )
                await shell_process.await_for_completion()
                result = await shell_process.afetch_result()
            finally:
                # Signal descendants of the shell to terminate. The enclosing
                # `open_process` context manager handles the wait on the direct
                # process during its own cleanup.
                _signal_process_tree(process, signal.SIGTERM)

        return result

    @async_dispatch(arun)
    def run(self, **open_kwargs: dict[str, Any]) -> list[str]:
        """
        Runs a shell command (sync version), but unlike the trigger method,
        additionally waits and fetches the result directly, automatically managing
        the context. This method is ideal for short-lasting shell commands;
        for long-lasting shell commands, it is
        recommended to use the `trigger` method instead.

        Args:
            **open_kwargs: Additional keyword arguments to pass to subprocess.Popen.

        Returns:
            The lines output from the shell command as a list.

        Examples:
            Sleep for 5 seconds and then print "Hello, world!":
            ```python
            from prefect_shell import ShellOperation

            shell_output = ShellOperation(
                commands=["sleep 5", "echo 'Hello, world!'"]
            ).run()
            ```
        """
        input_open_kwargs = self._compile_kwargs_sync(**open_kwargs)
        process = subprocess.Popen(**input_open_kwargs)
        try:
            shell_process = ShellProcess(shell_operation=self, process=process)
            num_commands = len(self.commands)
            self.logger.info(
                f"PID {process.pid} triggered with {num_commands} commands running "
                f"inside the {(self.working_dir or '.')!r} directory."
            )
            shell_process.wait_for_completion()
            result = shell_process.fetch_result()
        finally:
            # Ensure the whole process tree is cleaned up, not just the shell.
            _close_sync_process_tree(process)

        return result

    async def aclose(self):
        """
        Close the job block (async version).
        """
        await self._exit_stack.aclose()
        self.logger.info("Successfully closed all open processes.")

    @async_dispatch(aclose)
    def close(self):
        """
        Close the job block (sync version).
        """
        self._sync_exit_stack.close()
        self.logger.info("Successfully closed all open processes.")

    async def __aenter__(self) -> "ShellOperation":
        """
        Asynchronous version of the enter method.
        """
        return self

    async def __aexit__(self, *exc_info: Any):
        """
        Asynchronous version of the exit method.
        """
        await self.aclose()

    def __enter__(self) -> "ShellOperation":
        """
        Enter the context of the job block.
        """
        return self

    def __exit__(self, *exc_info: Any):
        """
        Exit the context of the job block.
        """
        self.close()
