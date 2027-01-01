"""Tasks for interacting with shell commands"""

from __future__ import annotations

import asyncio
import codecs
import ctypes
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import AsyncExitStack, ExitStack, contextmanager
from contextvars import copy_context
from pathlib import PureWindowsPath
from typing import (
    IO,
    Any,
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Generator,
    Optional,
    Union,
)

import anyio
from anyio.abc import Process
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
_MAX_HELD_BYTES = 64 * 1024
_UNDECIDED_FLUSH_SECONDS = 0.5


def _is_windows_powershell(shell: str) -> bool:
    """Whether `shell` is Windows PowerShell, given by name or by path."""
    return PureWindowsPath(shell).name.lower().removesuffix(".exe") == "powershell"


def _console_encoding() -> str:
    """The encoding of the Windows console output code page.

    Shells on Windows, including Windows PowerShell and pwsh, write redirected
    output in this code page (the OEM code page when there is no console)
    unless the command selects another encoding. `utf-8` on other platforms.
    """
    if sys.platform != "win32":
        return "utf-8"
    kernel32 = ctypes.windll.kernel32
    encoding = f"cp{kernel32.GetConsoleOutputCP() or kernel32.GetOEMCP()}"
    try:
        codecs.lookup(encoding)
    except LookupError:
        return "utf-8"
    return encoding


def _decode_output(data: bytes, fallback: str) -> str:
    """Decode whole lines of shell output as UTF-8.

    A line that is not valid UTF-8 is decoded in the `fallback` encoding, so a
    command that selects UTF-8 output is read correctly whatever the console
    code page is.
    """
    lines: list[str] = []
    for line in data.splitlines(keepends=True):
        try:
            lines.append(line.decode())
        except UnicodeDecodeError:
            lines.append(line.decode(fallback, errors="replace"))
    return "".join(lines)


def _decode_stderr(data: bytes, fallback: str, complete: bool) -> str:
    """Decode the stderr of a command with `_decode_output`.

    Unless `complete`, reading stopped early, and an incomplete character at
    the end is left out.
    """
    if complete:
        return _decode_output(data, fallback)
    lines = data.splitlines(keepends=True)
    last = lines.pop() if lines else b""
    try:
        end = codecs.getincrementaldecoder("utf-8")().decode(last)
    except UnicodeDecodeError:
        end = codecs.getincrementaldecoder(fallback)(errors="replace").decode(last)
    return _decode_output(b"".join(lines), fallback) + end


async def _next_chunk(chunks: AsyncIterator[bytes]) -> Optional[bytes]:
    try:
        return await anext(chunks)
    except StopAsyncIteration:
        return None


async def _receive_lines(
    source: AsyncIterable[bytes], fallback: str
) -> AsyncGenerator[str, None]:
    """Decode shell output as it is received.

    Lines that have ended are decoded with `_decode_output`. The unfinished
    line at the end of a chunk is decoded as far as `_decode_partial_line`
    can without a second encoding decision for the same line, so output
    without a newline is not held back, however the pipe splits it. Held
    non-ASCII text is read as UTF-8 once the command has written nothing for
    `_UNDECIDED_FLUSH_SECONDS`, so it is logged while the command runs.
    """
    held = b""
    decoder: Optional[codecs.IncrementalDecoder] = None
    chunks = aiter(source)
    pending: Optional[asyncio.Future[Optional[bytes]]] = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(_next_chunk(chunks))
            if held and decoder is None:
                done, _ = await asyncio.wait(
                    {pending}, timeout=_UNDECIDED_FLUSH_SECONDS
                )
                if not done:
                    partial, held, decoder = _decode_partial_line(
                        held, fallback, settle=True
                    )
                    if partial:
                        yield partial
                    continue
            chunk, pending = await pending, None
            if chunk is None:
                break
            lines = (held + chunk).splitlines(keepends=True)
            held = (
                lines.pop() if lines and not lines[-1].endswith((b"\n", b"\r")) else b""
            )
            text = ""
            for line in lines:
                if decoder is None:
                    text += _decode_output(line, fallback)
                else:
                    text += decoder.decode(line, final=True)
                    decoder = None
            if decoder is None:
                partial, held, decoder = _decode_partial_line(held, fallback)
            else:
                partial, held = decoder.decode(held), b""
            if text or partial:
                yield text + partial
    finally:
        if pending is not None:
            pending.cancel()
    if decoder is not None:
        text = decoder.decode(held, final=True)
    else:
        text = _decode_output(held, fallback)
    if text:
        yield text


def _decode_partial_line(
    data: bytes, fallback: str, settle: bool = False
) -> tuple[str, bytes, Optional[codecs.IncrementalDecoder]]:
    """Decode an unfinished line as far as its encoding is settled.

    Its ASCII start reads the same in UTF-8 and in the console code page, so
    it is returned at once. Once the line is not valid UTF-8 it is decoded in
    `fallback`, and the decoder is returned to finish the line with. Until
    then, non-ASCII bytes are held back, because a later byte can still show
    that the line is in `fallback`. With `settle`, a line that is still valid
    UTF-8 and holds a whole non-ASCII character is read as UTF-8 to its end,
    as is any line once more than `_MAX_HELD_BYTES` are held.

    Returns the text, the held bytes and the decoder for the rest of the line
    once its encoding is decided.
    """
    try:
        codecs.getincrementaldecoder("utf-8")().decode(data)
    except UnicodeDecodeError:
        decoder = codecs.getincrementaldecoder(fallback)(errors="replace")
        return decoder.decode(data), b"", decoder
    ascii_end = next((i for i, byte in enumerate(data) if byte > 0x7F), len(data))
    overflow = len(data) - ascii_end > _MAX_HELD_BYTES
    if settle or overflow:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        text = decoder.decode(data)
        # Only an incomplete character held: it can still be in `fallback`.
        if overflow or len(text) > ascii_end:
            return text, b"", decoder
    return data[:ascii_end].decode(), data[ascii_end:], None


def _receive_text(source: Any) -> AsyncIterable[str]:
    """Decode the output of a shell process as it is received."""
    if sys.platform != "win32":
        return TextReceiveStream(source)
    return _receive_lines(source, _console_encoding())


def _take_lines(held: list[str], text: str, sep: str) -> list[str]:
    """Add received `text` to the unfinished line in `held`.

    Return the lines that `text` ends. Only `text` is searched for a line end,
    so a long line received in many parts is not searched again for each part.
    """
    end = max(text.rfind("\n"), text.rfind("\r")) + 1
    if not end:
        held.append(text)
        return []
    ended = "".join(held) + text[:end]
    held[:] = [text[end:]]
    # Remove only the last line end, so that empty lines in `ended` stay.
    ended = ended[:-2] if ended.endswith("\r\n") else ended[:-1]
    lines = [line.removesuffix("\r") for line in ended.split(sep)]
    if end == len(text):
        # Nothing follows the last line yet, so it can be the last of the output.
        lines[-1] = lines[-1].rstrip()
    return lines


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
        if _is_windows_powershell(shell):
            # Windows PowerShell 5.1 reads a script without a BOM in the ANSI
            # code page, which garbles non-ASCII text in the command.
            tmp.write(codecs.BOM_UTF8)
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
                # A line can be streamed in parts; it is added to `lines` once
                # whole.
                unfinished: list[str] = []
                async for text in _receive_text(process.stdout):
                    logger.log(level=stream_level, msg=text)
                    lines.extend(_take_lines(unfinished, text, "\n"))
                if "".join(unfinished):
                    lines.extend("".join(unfinished).rstrip().split("\n"))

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
                # character; leave that partial character out.
                stderr = _decode_stderr(data, _console_encoding(), stderr_complete)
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

    async def _capture_output(self, source: Any, output_label: str):
        """
        Capture output from source (async version for anyio Process).
        """
        # A line can be streamed in parts; it is added to `_output` once whole.
        unfinished: list[str] = []
        async for output in _receive_text(source):
            text = output.rstrip()
            if self._shell_operation.stream_output:
                self.logger.info(self._format_output_log(output_label, text))
            self._output.extend(_take_lines(unfinished, output, os.linesep))
        if "".join(unfinished):
            self._output.extend("".join(unfinished).rstrip().split(os.linesep))

    def _capture_output_sync(
        self,
        source: IO[bytes],
        output_label: str,
        include_in_output: bool,
    ) -> None:
        """
        Capture output from source (sync version for subprocess pipes).
        """
        fallback = _console_encoding()
        for line in iter(source.readline, b""):
            text = _decode_output(line, fallback).rstrip()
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

        await asyncio.gather(
            self._capture_output(self._process.stdout, "stream output"),
            self._capture_output(self._process.stderr, "stderr"),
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
            if self.shell is None and sys.platform == "win32" or extension == ".ps1":
                shell = "powershell"
            elif self.shell is None:
                shell = "bash"
            else:
                shell = self.shell.lower()

            if _is_windows_powershell(shell):
                # Windows PowerShell 5.1 reads a script without a BOM in the ANSI
                # code page, which garbles non-ASCII text in the commands.
                temp_file.write(codecs.BOM_UTF8)
            temp_file.write(joined_commands.encode())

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
