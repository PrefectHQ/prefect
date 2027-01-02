import asyncio
import contextvars
import errno
import os
import shlex
import signal
import subprocess
import sys
import threading
from collections.abc import AsyncGenerator, Mapping, MutableMapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from types import FrameType
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    AnyStr,
    Callable,
    Optional,
    TextIO,
    Union,
    cast,
    overload,
)

import anyio
import anyio.abc
from anyio.streams.text import TextReceiveStream, TextSendStream
from typing_extensions import TypeAlias, TypeVar

if TYPE_CHECKING:
    from _typeshed import StrOrBytesPath

TextSink: TypeAlias = Union[anyio.AsyncFile[AnyStr], TextIO, TextSendStream]
PrintFn: TypeAlias = Callable[[str], object]
T = TypeVar("T", infer_variance=True)
_UNWRITABLE_STDIO_ERRNOS = frozenset({errno.EINVAL, errno.EBADF})
_STDIO_SINKS: contextvars.ContextVar[tuple[object, ...]] = contextvars.ContextVar(
    "_STDIO_SINKS", default=()
)


def sanitize_subprocess_env(
    env: Mapping[str, str | None] | None,
    *,
    remove_from: MutableMapping[str, str] | None = None,
) -> dict[str, str]:
    """
    Normalize environment variables before launching a subprocess.

    `None` means "omit this key" for subprocess launch paths. Downstream APIs
    like `subprocess`, `anyio.open_process`, and `os.environ.update(...)` all
    expect concrete string values.

    When applying sanitized values to an existing environment mapping, pass
    `remove_from` to also delete keys whose incoming value is `None` before
    updating with the returned mapping.
    """
    if not env:
        return {}

    if remove_from is not None:
        for key, value in env.items():
            if value is None:
                remove_from.pop(key, None)

    return {key: value for key, value in env.items() if value is not None}


if sys.platform == "win32":
    from ctypes import (
        POINTER,
        WINFUNCTYPE,
        byref,
        c_int,
        c_uint,
        c_void_p,
        c_wchar_p,
        windll,
    )

    _windows_process_group_pids = set()
    _command_line_to_argv = windll.shell32.CommandLineToArgvW
    _command_line_to_argv.argtypes = [c_wchar_p, POINTER(c_int)]
    _command_line_to_argv.restype = POINTER(c_wchar_p)
    _local_free = windll.kernel32.LocalFree
    _local_free.argtypes = [c_void_p]
    _local_free.restype = c_void_p

    @WINFUNCTYPE(c_int, c_uint)
    def _win32_ctrl_handler(dwCtrlType: object) -> int:
        """
        A callback function for handling CTRL events cleanly on Windows. When called,
        this function will terminate all running win32 subprocesses the current
        process started in new process groups.
        """
        for pid in _windows_process_group_pids:
            try:
                os.kill(pid, signal.CTRL_BREAK_EVENT)
            except OSError:
                # process is already terminated
                pass

        # returning 0 lets the next handler in the chain handle the signal
        return 0

    # anyio process wrapper classes
    @dataclass(eq=False)
    class StreamReaderWrapper(anyio.abc.ByteReceiveStream):
        _stream: asyncio.StreamReader

        async def receive(self, max_bytes: int = 65536) -> bytes:
            data = await self._stream.read(max_bytes)
            if data:
                return data
            else:
                raise anyio.EndOfStream

        async def aclose(self) -> None:
            self._stream.feed_eof()

    @dataclass(eq=False)
    class StreamWriterWrapper(anyio.abc.ByteSendStream):
        _stream: asyncio.StreamWriter

        async def send(self, item: bytes) -> None:
            self._stream.write(item)
            await self._stream.drain()

        async def aclose(self) -> None:
            self._stream.close()

    @dataclass(eq=False)
    class Process(anyio.abc.Process):
        _process: asyncio.subprocess.Process
        _stdin: Union[StreamWriterWrapper, None]
        _stdout: Union[StreamReaderWrapper, None]
        _stderr: Union[StreamReaderWrapper, None]

        async def aclose(self) -> None:
            if self._stdin:
                await self._stdin.aclose()
            if self._stdout:
                await self._stdout.aclose()
            if self._stderr:
                await self._stderr.aclose()

            await self.wait()

        async def wait(self) -> int:
            return await self._process.wait()

        def terminate(self) -> None:
            self._process.terminate()

        def kill(self) -> None:
            self._process.kill()

        def send_signal(self, signal: int) -> None:
            self._process.send_signal(signal)

        @property
        def pid(self) -> int:
            return self._process.pid

        @property
        def returncode(self) -> Union[int, None]:
            return self._process.returncode

        @property
        def stdin(self) -> Union[anyio.abc.ByteSendStream, None]:
            return self._stdin

        @property
        def stdout(self) -> Union[anyio.abc.ByteReceiveStream, None]:
            return self._stdout

        @property
        def stderr(self) -> Union[anyio.abc.ByteReceiveStream, None]:
            return self._stderr

    async def _open_anyio_process(
        command: list[str],
        *,
        stdin: Union[int, IO[Any], None] = None,
        stdout: Union[int, IO[Any], None] = None,
        stderr: Union[int, IO[Any], None] = None,
        cwd: Optional["StrOrBytesPath"] = None,
        env: Optional[Mapping[str, str]] = None,
        start_new_session: bool = False,
        **kwargs: Any,
    ) -> Process:
        """
        Open a subprocess and return a `Process` object.

        Args:
            command: The command to run
            kwargs: Additional arguments to pass to `asyncio.create_subprocess_exec`

        Returns:
            A `Process` object
        """
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            env=env,
            start_new_session=start_new_session,
            **kwargs,
        )

        return Process(
            process,
            StreamWriterWrapper(process.stdin) if process.stdin else None,
            StreamReaderWrapper(process.stdout) if process.stdout else None,
            StreamReaderWrapper(process.stderr) if process.stderr else None,
        )


def _parse_prefect_serialized_command(command: str) -> list[str] | None:
    """Return argv for strings produced by `command_to_string`, if any."""
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return None

    if shlex.join(parts) != command:
        return None

    return parts


if sys.platform == "win32":

    def _split_windows_command_string(command: str) -> list[str]:
        argc = c_int(0)
        argv = _command_line_to_argv(c_wchar_p(command), byref(argc))
        if not argv:
            raise OSError("CommandLineToArgvW failed to parse command string.")
        try:
            return [argv[index] for index in range(argc.value)]
        finally:
            _local_free(argv)

else:

    def _split_windows_command_string(command: str) -> list[str]:
        # Preserve pre-existing behavior for local tests on non-Windows hosts.
        return shlex.split(command, posix=False)


def command_to_string(command: list[str]) -> str:
    """
    Serialize a command list to a platform-neutral string.

    We use POSIX shell quoting so stored commands round-trip across platforms
    when paired with `command_from_string`.
    """
    return shlex.join(command)


def command_from_string(command: str) -> list[str]:
    """
    Parse a command string back into argv tokens.

    Prefect-owned command strings use POSIX shell quoting. Other command
    strings keep native parsing so existing Windows configuration still works.
    """
    serialized_command = _parse_prefect_serialized_command(command)
    if serialized_command is not None:
        return serialized_command

    if sys.platform == "win32":
        return _split_windows_command_string(command)

    return shlex.split(command, posix=True)


_PROCESS_TERMINATE_GRACE_PERIOD_SECONDS = 5.0


async def _close_process_pipes(process: anyio.abc.Process) -> None:
    """Close stdio streams and underlying asyncio pipe transports."""
    transport = getattr(process, "_transport", None)
    if not isinstance(transport, asyncio.SubprocessTransport):
        inner_process = getattr(process, "_process", None)
        transport = getattr(inner_process, "_transport", None)

    for fd, stream in (
        (0, process.stdin),
        (1, process.stdout),
        (2, process.stderr),
    ):
        if stream is not None:
            await stream.aclose()
            if isinstance(transport, asyncio.SubprocessTransport) and (
                pipe := transport.get_pipe_transport(fd)
            ):
                pipe.close()


@asynccontextmanager
async def open_process(
    command: list[str], **kwargs: Any
) -> AsyncGenerator[anyio.abc.Process, Any]:
    """
    Like `anyio.open_process` but with:
    - Support for Windows process groups
    - Termination of the process on exception during yield
    - Forced cleanup of process resources during cancellation

    Pass an argument list. To run shell commands, invoke the shell explicitly.
    """
    if not TYPE_CHECKING:
        if not isinstance(command, list):
            raise TypeError(
                "The command passed to open process must be a list. You passed the command"
                f"'{command}', which is type '{type(command)}'."
            )

    if sys.platform == "win32":
        process = await _open_anyio_process(command, **kwargs)
    else:
        process = await anyio.open_process(command, **kwargs)

    # if there's a creationflags kwarg and it contains CREATE_NEW_PROCESS_GROUP,
    # use SetConsoleCtrlHandler to handle CTRL-C
    win32_process_group = False
    if (
        sys.platform == "win32"
        and "creationflags" in kwargs
        and kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    ):
        win32_process_group = True
        _windows_process_group_pids.add(process.pid)
        # Add a handler for CTRL-C. Re-adding the handler is safe as Windows
        # will not add a duplicate handler if _win32_ctrl_handler is
        # already registered.
        windll.kernel32.SetConsoleCtrlHandler(_win32_ctrl_handler, 1)

    try:
        async with process:
            try:
                yield process
            except BaseException:
                # Terminate before Process.__aexit__ calls aclose(), which waits
                # for the subprocess to exit and would otherwise hang on a
                # still-running process when a non-cancellation exception occurs.
                # Give the child a brief grace period to exit on SIGTERM, then
                # force-kill it if it is still running. Keep `async with process`
                # so cancellation still reaches Process.aclose() unshielded.
                if process.returncode is None:
                    try:
                        process.terminate()
                    except OSError:
                        # Occurs if the process is already terminated
                        pass
                    else:
                        pipes_closed = False
                        try:
                            # Close stdio streams and underlying pipe transports
                            # before waiting: children waiting on stdin EOF during
                            # SIGTERM cleanup can finish cleanly, and children that
                            # fill stdout/stderr pipes cannot block wait() on older
                            # AnyIO / Python 3.11-3.12.
                            with anyio.CancelScope(shield=True):
                                await _close_process_pipes(process)
                            pipes_closed = True
                            with anyio.move_on_after(
                                _PROCESS_TERMINATE_GRACE_PERIOD_SECONDS
                            ):
                                await process.wait()
                        finally:
                            if process.returncode is None:
                                try:
                                    process.kill()
                                except OSError:
                                    pass
                                # Reap the killed process through asyncio's child
                                # watcher before Process.aclose() can call
                                # transport.close() -> Popen.poll(), which would
                                # otherwise race with waitpid() and report 255.
                                with anyio.CancelScope(shield=True):
                                    if not pipes_closed:
                                        await _close_process_pipes(process)
                                    await process.wait()
                raise
    finally:
        try:
            process.terminate()
        except OSError:
            # Occurs if the process is already terminated
            pass

        if sys.platform == "win32" and win32_process_group:
            _windows_process_group_pids.discard(process.pid)

        # Ensure the process resource is closed. If not shielded from cancellation,
        # this resource can be left open and the subprocess output can appear after
        # the parent process has exited.
        with anyio.CancelScope(shield=True):
            await process.aclose()


@overload
async def run_process(
    command: list[str],
    *,
    stream_output: Union[
        bool, tuple[Optional[TextSink[str]], Optional[TextSink[str]]]
    ] = ...,
    task_status: anyio.abc.TaskStatus[T] = ...,
    task_status_handler: Callable[[anyio.abc.Process], T] = ...,
    **kwargs: Any,
) -> anyio.abc.Process: ...


@overload
async def run_process(
    command: list[str],
    *,
    stream_output: Union[
        bool, tuple[Optional[TextSink[str]], Optional[TextSink[str]]]
    ] = ...,
    task_status: Optional[anyio.abc.TaskStatus[int]] = ...,
    task_status_handler: None = None,
    **kwargs: Any,
) -> anyio.abc.Process: ...


@overload
async def run_process(
    command: list[str],
    *,
    stream_output: Union[
        bool, tuple[Optional[TextSink[str]], Optional[TextSink[str]]]
    ] = False,
    task_status: Optional[anyio.abc.TaskStatus[T]] = None,
    task_status_handler: Optional[Callable[[anyio.abc.Process], T]] = None,
    **kwargs: Any,
) -> anyio.abc.Process: ...


async def run_process(
    command: list[str],
    *,
    stream_output: Union[
        bool, tuple[Optional[TextSink[str]], Optional[TextSink[str]]]
    ] = False,
    task_status: Optional[anyio.abc.TaskStatus[T]] = None,
    task_status_handler: Optional[Callable[[anyio.abc.Process], T]] = None,
    **kwargs: Any,
) -> anyio.abc.Process:
    """
    Like `anyio.run_process` but with:

    - Use of our `open_process` utility to ensure resources are cleaned up
    - Simple `stream_output` support to connect the subprocess to the parent stdout/err
    - Support for submission with `TaskGroup.start` marking as 'started' after the
        process has been created. When used, the PID is returned to the task status.

    """
    captured_stdio: tuple[object, ...] = ()
    if stream_output is True:
        default_stdio = (sys.stdout, sys.stderr)
        captured_stdio = default_stdio
        stream_output = default_stdio

    async with open_process(
        command,
        stdout=subprocess.PIPE if stream_output else subprocess.DEVNULL,
        stderr=subprocess.PIPE if stream_output else subprocess.DEVNULL,
        **kwargs,
    ) as process:
        if task_status is not None:
            value: T = cast(T, process.pid)
            if task_status_handler:
                value = task_status_handler(process)
            task_status.started(value)

        if stream_output:
            token = _STDIO_SINKS.set(captured_stdio) if captured_stdio else None
            try:
                await consume_process_output(
                    process, stdout_sink=stream_output[0], stderr_sink=stream_output[1]
                )
            except Exception:
                # Keep draining both pipes after an output sink fails so the process
                # can finish without blocking on a full stdout or stderr buffer.
                await _drain_process_output(process)
                await process.wait()
                raise
            finally:
                if token is not None:
                    _STDIO_SINKS.reset(token)

        await process.wait()

    return process


async def _drain_process_output(process: anyio.abc.Process) -> None:
    async with anyio.create_task_group() as tg:
        if process.stdout is not None:
            tg.start_soon(
                stream_text,
                TextReceiveStream(process.stdout, errors="replace"),
            )
        if process.stderr is not None:
            tg.start_soon(
                stream_text,
                TextReceiveStream(process.stderr, errors="replace"),
            )


async def consume_process_output(
    process: anyio.abc.Process,
    stdout_sink: Optional[TextSink[str]] = None,
    stderr_sink: Optional[TextSink[str]] = None,
) -> None:
    async with anyio.create_task_group() as tg:
        if process.stdout is not None:
            tg.start_soon(
                stream_text,
                TextReceiveStream(process.stdout, errors="replace"),
                stdout_sink,
            )
        if process.stderr is not None:
            tg.start_soon(
                stream_text,
                TextReceiveStream(process.stderr, errors="replace"),
                stderr_sink,
            )


def _is_stdio_sink(sink: object, captured_stdio: tuple[object, ...]) -> bool:
    return any(
        sink is stdio
        for stdio in (
            *captured_stdio,
            sys.stdout,
            sys.stderr,
            sys.__stdout__,
            sys.__stderr__,
        )
    )


async def stream_text(
    source: TextReceiveStream, *sinks: Optional[TextSink[str]]
) -> None:
    """
    Forward text chunks from `source` to each non-None sink.

    Daemonized workers on Windows can run with invalid, detached, or closed
    standard handles where writes or flushes raise `OSError` with `EINVAL` or
    `EBADF`. Drop failing stdio sinks once and keep draining `source` (even if
    no active sinks remain) so the subprocess cannot block on a full pipe.
    Errors from non-stdio sinks and other `OSError` errnos still propagate.
    """
    captured_stdio = _STDIO_SINKS.get()
    active_sinks = [
        (
            (
                anyio.wrap_file(cast(IO[str], sink))
                if hasattr(sink, "write") and hasattr(sink, "flush")
                else sink
            ),
            _is_stdio_sink(sink, captured_stdio),
        )
        for sink in sinks
        if sink is not None
    ]
    async for item in source:
        broken_indices: set[int] = set()
        for idx, (sink, is_stdio) in enumerate(active_sinks):
            if isinstance(sink, TextSendStream):
                await sink.send(item)
            elif isinstance(sink, anyio.AsyncFile):
                try:
                    await sink.write(item)
                    await sink.flush()
                except OSError as exc:
                    if is_stdio and exc.errno in _UNWRITABLE_STDIO_ERRNOS:
                        # Stop retrying this broken stdio sink, but continue
                        # draining `source` and feeding any remaining sinks.
                        broken_indices.add(idx)
                        continue
                    raise
        if broken_indices:
            active_sinks = [
                entry
                for idx, entry in enumerate(active_sinks)
                if idx not in broken_indices
            ]


def _register_signal(
    signum: int,
    handler: Optional[
        Union[Callable[[int, Optional[FrameType]], Any], int, signal.Handlers]
    ],
) -> None:
    if threading.current_thread() is threading.main_thread():
        signal.signal(signum, handler)


def forward_signal_handler(
    pid: int, signum: int, *signums: int, process_name: str, print_fn: PrintFn
) -> None:
    """Forward subsequent signum events (e.g. interrupts) to respective signums."""
    current_signal, future_signals = signums[0], signums[1:]

    # avoid RecursionError when setting up a direct signal forward to the same signal for the main pid
    original_handler = None
    avoid_infinite_recursion = signum == current_signal and pid == os.getpid()
    if avoid_infinite_recursion:
        # store the vanilla handler so it can be temporarily restored below
        original_handler = signal.getsignal(current_signal)

    def handler(*arg: Any) -> None:
        print_fn(
            f"Received {getattr(signum, 'name', signum)}. "
            f"Sending {getattr(current_signal, 'name', current_signal)} to"
            f" {process_name} (PID {pid})..."
        )
        if avoid_infinite_recursion:
            signal.signal(current_signal, original_handler)
        os.kill(pid, current_signal)
        if future_signals:
            forward_signal_handler(
                pid,
                signum,
                *future_signals,
                process_name=process_name,
                print_fn=print_fn,
            )

    # register current and future signal handlers
    _register_signal(signum, handler)


def setup_signal_handlers_server(
    pid: int, process_name: str, print_fn: PrintFn
) -> None:
    """Handle interrupts of the server gracefully."""
    setup_handler = partial(
        forward_signal_handler, pid, process_name=process_name, print_fn=print_fn
    )
    # when server receives a signal, it needs to be propagated to the uvicorn subprocess
    if sys.platform == "win32":
        # on Windows, use CTRL_BREAK_EVENT as SIGTERM is useless:
        # https://bugs.python.org/issue26350
        setup_handler(signal.SIGINT, signal.CTRL_BREAK_EVENT)
    else:
        # first interrupt: SIGTERM, second interrupt: SIGKILL
        setup_handler(signal.SIGINT, signal.SIGTERM, signal.SIGKILL)
        # forward first SIGTERM directly, send SIGKILL on subsequent SIGTERM
        setup_handler(signal.SIGTERM, signal.SIGTERM, signal.SIGKILL)


def setup_signal_handlers_agent(pid: int, process_name: str, print_fn: PrintFn) -> None:
    """Handle interrupts of the agent gracefully."""
    setup_handler = partial(
        forward_signal_handler, pid, process_name=process_name, print_fn=print_fn
    )
    # when agent receives SIGINT, it stops dequeueing new FlowRuns, and runs until the subprocesses finish
    # the signal is not forwarded to subprocesses, so they can continue to run and hopefully still complete
    if sys.platform == "win32":
        # on Windows, use CTRL_BREAK_EVENT as SIGTERM is useless:
        # https://bugs.python.org/issue26350
        setup_handler(signal.SIGINT, signal.CTRL_BREAK_EVENT)
    else:
        # forward first SIGINT directly, send SIGKILL on subsequent interrupt
        setup_handler(signal.SIGINT, signal.SIGINT, signal.SIGKILL)
        # first SIGTERM: send SIGINT, send SIGKILL on subsequent SIGTERM
        setup_handler(signal.SIGTERM, signal.SIGINT, signal.SIGKILL)


def setup_signal_handlers_worker(
    pid: int, process_name: str, print_fn: PrintFn
) -> None:
    """Handle interrupts of workers gracefully."""
    setup_handler = partial(
        forward_signal_handler, pid, process_name=process_name, print_fn=print_fn
    )
    # when agent receives SIGINT, it stops dequeueing new FlowRuns, and runs until the subprocesses finish
    # the signal is not forwarded to subprocesses, so they can continue to run and hopefully still complete
    if sys.platform == "win32":
        # on Windows, use CTRL_BREAK_EVENT as SIGTERM is useless:
        # https://bugs.python.org/issue26350
        setup_handler(signal.SIGINT, signal.CTRL_BREAK_EVENT)
    else:
        # forward first SIGINT directly, send SIGKILL on subsequent interrupt
        setup_handler(signal.SIGINT, signal.SIGINT, signal.SIGKILL)
        # first SIGTERM: send SIGINT, send SIGKILL on subsequent SIGTERM
        setup_handler(signal.SIGTERM, signal.SIGINT, signal.SIGKILL)


def get_sys_executable() -> str:
    return sys.executable
