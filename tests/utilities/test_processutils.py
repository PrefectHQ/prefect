import asyncio
import errno
import io
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest import mock

import anyio
import pytest
from anyio import create_memory_object_stream
from anyio.streams.text import TextReceiveStream

import prefect.utilities.processutils
from prefect.utilities.processutils import (
    command_from_string,
    command_to_string,
    open_process,
    run_process,
    sanitize_subprocess_env,
    stream_text,
)


class TestSanitizeSubprocessEnv:
    def test_drops_none_values(self):
        assert sanitize_subprocess_env({"KEEP_ME": "value", "DROP_ME": None}) == {
            "KEEP_ME": "value"
        }

    def test_removes_none_values_from_target_mapping(self):
        target = {"KEEP_ME": "original", "DROP_ME": "stale", "OTHER": "value"}

        sanitized = sanitize_subprocess_env(
            {"KEEP_ME": "new", "DROP_ME": None}, remove_from=target
        )

        assert sanitized == {"KEEP_ME": "new"}
        assert target == {"KEEP_ME": "original", "OTHER": "value"}


class TestCommandSerialization:
    @pytest.mark.parametrize(
        "command",
        [
            ["python", "-m", "prefect.engine"],
            [r"C:\Program Files\Python\python.exe", "-X", "utf8"],
            [r"C:\Users\O'Brien\Python\python.exe", "-m", "prefect.engine"],
            [
                r"C:\Program Files\Python\python.exe",
                "-m",
                "prefect.bundles.execute",
                "--key",
                r"C:\tmp\bundle key.json",
            ],
        ],
    )
    def test_round_trip_command_strings(self, command):
        assert command_from_string(command_to_string(command)) == command

    def test_prefect_serialized_windows_commands_round_trip_on_windows(
        self, monkeypatch
    ):
        monkeypatch.setattr(prefect.utilities.processutils.sys, "platform", "win32")

        command = command_to_string(
            [r"C:\Program Files\Python\python.exe", "-m", "prefect.engine"]
        )

        assert command_from_string(command) == [
            r"C:\Program Files\Python\python.exe",
            "-m",
            "prefect.engine",
        ]

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            (
                r"C:\Python311\python.exe -m prefect.engine",
                [r"C:\Python311\python.exe", "-m", "prefect.engine"],
            ),
            (
                r"C:\Users\O'Brien\Python\python.exe -m prefect.engine",
                [r"C:\Users\O'Brien\Python\python.exe", "-m", "prefect.engine"],
            ),
        ],
    )
    def test_windows_native_commands_use_windows_parser(
        self, monkeypatch, command, expected
    ):
        mock_parser = mock.Mock(return_value=expected)

        monkeypatch.setattr(prefect.utilities.processutils.sys, "platform", "win32")
        monkeypatch.setattr(
            prefect.utilities.processutils,
            "_split_windows_command_string",
            mock_parser,
        )

        assert command_from_string(command) == expected
        mock_parser.assert_called_once_with(command)

    @pytest.mark.windows
    def test_parses_quoted_windows_command_string(self):
        command = '"C:\\Program Files\\Python\\python.exe" -X utf8'

        assert command_from_string(command) == [
            r"C:\Program Files\Python\python.exe",
            "-X",
            "utf8",
        ]


class TestRunProcess:
    echo_cmd = [sys.executable, "-c", "print('hello world')"]

    async def test_run_process_hides_output(self, capsys):
        process = await run_process(self.echo_cmd, stream_output=False)
        assert process.returncode == 0
        out, err = capsys.readouterr()
        assert out == ""
        assert err == ""

    async def test_run_process_captures_stdout(self, capsys):
        process = await run_process(self.echo_cmd, stream_output=True)
        assert process.returncode == 0
        out, err = capsys.readouterr()
        assert out.strip() == "hello world"
        assert err == ""

    @pytest.mark.skipif(
        sys.platform == "win32", reason="stderr redirect does not work on Windows"
    )
    async def test_run_process_captures_stderr(self, capsys):
        process = await run_process(
            ["bash", "-c", ">&2 echo hello world"], stream_output=True
        )
        assert process.returncode == 0
        out, err = capsys.readouterr()
        assert out == ""
        assert err.strip() == "hello world"

    async def test_run_process_allows_stdout_fd(self, tmp_path):
        with open(tmp_path / "output.txt", "wt") as fout:
            process = await run_process(self.echo_cmd, stream_output=(fout, None))

        assert process.returncode == 0
        assert (tmp_path / "output.txt").read_text().strip() == "hello world"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="stderr redirect does not work on Windows"
    )
    async def test_run_process_allows_stderr_fd(self, tmp_path):
        with open(tmp_path / "output.txt", "wt") as fout:
            process = await run_process(
                ["bash", "-c", ">&2 echo hello world"], stream_output=(None, fout)
            )
        assert process.returncode == 0
        assert (tmp_path / "output.txt").read_text().strip() == "hello world"

    class DummyWrapper:
        def __init__(self, wrapped):
            self.__wrapped = wrapped

        def __getattr__(self, name):
            return getattr(self.__wrapped, name)

    async def test_run_process_allows_stdout_wrapper(self, tmp_path):
        with open(tmp_path / "output.txt", "wt") as fout:
            process = await run_process(
                self.echo_cmd, stream_output=(self.DummyWrapper(fout), None)
            )

        assert process.returncode == 0
        assert (tmp_path / "output.txt").read_text().strip() == "hello world"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="stderr redirect does not work on Windows"
    )
    async def test_run_process_allows_stderr_wrapper(self, tmp_path):
        with open(tmp_path / "output.txt", "wt") as fout:
            process = await run_process(
                ["bash", "-c", ">&2 echo hello world"],
                stream_output=(None, self.DummyWrapper(fout)),
            )
        assert process.returncode == 0
        assert (tmp_path / "output.txt").read_text().strip() == "hello world"

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="printf with octal escapes not available on Windows",
    )
    async def test_run_process_handles_non_utf8_output(self, capsys):
        """Subprocess output containing non-UTF-8 bytes should not crash the
        process monitor. Instead, undecodable bytes are replaced with the
        Unicode replacement character."""
        # \xb2 is a lone continuation byte that is invalid in UTF-8
        process = await run_process(
            ["bash", "-c", r"printf 'hello\xb2world'"],
            stream_output=True,
        )
        assert process.returncode == 0
        out, _ = capsys.readouterr()
        # The replacement character \ufffd should appear where the invalid byte was
        assert "hello" in out
        assert "world" in out
        assert "\ufffd" in out

    async def test_run_process_drains_output_after_stream_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        completed = tmp_path / "completed"
        script = (
            "import pathlib, sys; "
            "sys.stdout.write('x' * 1_000_000); sys.stdout.flush(); "
            "sys.stderr.write('x' * 1_000_000); sys.stderr.flush(); "
            f"pathlib.Path({str(completed)!r}).write_text('done')"
        )
        consume_process_output = mock.AsyncMock(
            side_effect=RuntimeError("stream failed")
        )
        monkeypatch.setattr(
            prefect.utilities.processutils,
            "consume_process_output",
            consume_process_output,
        )

        with pytest.raises(RuntimeError, match="stream failed"):
            await run_process([sys.executable, "-c", script], stream_output=True)

        consume_process_output.assert_awaited_once()
        assert completed.read_text() == "done"

    @pytest.mark.parametrize("err_no", [errno.EINVAL, errno.EBADF])
    @pytest.mark.parametrize("fail_on", ["write", "flush"])
    @pytest.mark.parametrize("stdio_name", ["stdout", "stderr"])
    async def test_stream_text_drops_unwritable_stdio_sink_and_drains(
        self,
        monkeypatch: pytest.MonkeyPatch,
        err_no: int,
        fail_on: str,
        stdio_name: str,
    ):
        class BrokenStdio:
            def __init__(self) -> None:
                self.write_calls = 0
                self.flush_calls = 0

            def write(self, data: str) -> int:
                self.write_calls += 1
                if fail_on == "write":
                    raise OSError(err_no, os.strerror(err_no))
                return len(data)

            def flush(self) -> None:
                self.flush_calls += 1
                if fail_on == "flush":
                    raise OSError(err_no, os.strerror(err_no))

        broken = BrokenStdio()
        healthy = io.StringIO()
        monkeypatch.setattr(sys, stdio_name, broken)

        send_stream, receive_stream = create_memory_object_stream[bytes](
            max_buffer_size=4
        )
        async with send_stream:
            await send_stream.send(b"first ")
            await send_stream.send(b"second")

        async with receive_stream:
            await stream_text(TextReceiveStream(receive_stream), broken, healthy)

        assert healthy.getvalue() == "first second"
        assert broken.write_calls == 1
        assert broken.flush_calls == (1 if fail_on == "flush" else 0)

    async def test_stream_text_propagates_non_stdio_einval(self):
        class BrokenFile:
            def write(self, data: str) -> int:
                raise OSError(errno.EINVAL, "Invalid argument")

            def flush(self) -> None:
                pass

        send_stream, receive_stream = create_memory_object_stream[bytes](
            max_buffer_size=2
        )
        async with send_stream:
            await send_stream.send(b"hello")

        with pytest.raises(OSError) as exc_info:
            async with receive_stream:
                await stream_text(TextReceiveStream(receive_stream), BrokenFile())

        assert exc_info.value.errno == errno.EINVAL

    async def test_stream_text_propagates_other_oserror_from_stdio(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        class FullDiskStdio:
            def write(self, data: str) -> int:
                raise OSError(errno.ENOSPC, "No space left on device")

            def flush(self) -> None:
                pass

        broken = FullDiskStdio()
        monkeypatch.setattr(sys, "stdout", broken)

        send_stream, receive_stream = create_memory_object_stream[bytes](
            max_buffer_size=2
        )
        async with send_stream:
            await send_stream.send(b"hello")

        with pytest.raises(OSError) as exc_info:
            async with receive_stream:
                await stream_text(TextReceiveStream(receive_stream), broken)

        assert exc_info.value.errno == errno.ENOSPC

    async def test_stream_text_drains_when_sole_stdio_sink_fails_on_second_chunk(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        class FailsOnSecondChunk:
            def __init__(self) -> None:
                self.write_calls = 0

            def write(self, data: str) -> int:
                self.write_calls += 1
                if self.write_calls == 2:
                    raise OSError(errno.EINVAL, "Invalid argument")
                return len(data)

            def flush(self) -> None:
                pass

        broken = FailsOnSecondChunk()
        monkeypatch.setattr(sys, "stdout", broken)

        send_stream, receive_stream = create_memory_object_stream[bytes](
            max_buffer_size=4
        )
        async with send_stream:
            await send_stream.send(b"one")
            await send_stream.send(b"two")
            await send_stream.send(b"three")

        async with receive_stream:
            await stream_text(TextReceiveStream(receive_stream), broken)

        assert broken.write_calls == 2

    async def test_run_process_drops_snapshotted_stdio_even_if_redirected(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        class BrokenStdio:
            def __init__(self) -> None:
                self.write_calls = 0

            def write(self, data: str) -> int:
                self.write_calls += 1
                raise OSError(errno.EINVAL, "Invalid argument")

            def flush(self) -> None:
                pass

        broken = BrokenStdio()
        replacement = io.StringIO()
        orig_consume = prefect.utilities.processutils.consume_process_output

        async def swap_stdout_then_consume(*args, **kwargs):
            monkeypatch.setattr(sys, "stdout", replacement)
            await orig_consume(*args, **kwargs)

        monkeypatch.setattr(sys, "stdout", broken)
        monkeypatch.setattr(
            prefect.utilities.processutils,
            "consume_process_output",
            swap_stdout_then_consume,
        )

        process = await run_process(self.echo_cmd, stream_output=True)

        assert process.returncode == 0
        assert broken.write_calls == 1
        assert replacement.getvalue() == ""

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="Windows closed pipes raise OSError(EINVAL) instead of BrokenPipeError",
    )
    @pytest.mark.windows
    async def test_run_process_completes_with_closed_stdout_pipe_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        broken_stdout = None
        try:
            broken_stdout = os.fdopen(write_fd, "w")
            monkeypatch.setattr(sys, "stdout", broken_stdout)
            process = await run_process(self.echo_cmd, stream_output=True)
            assert process.returncode == 0
        finally:
            if broken_stdout is not None:
                try:
                    broken_stdout.close()
                except OSError:
                    pass
            else:
                os.close(write_fd)


class TestOpenProcess:
    str_cmd = "ls -a"
    list_cmd = [sys.executable, "-c", "pass"]

    async def test_errors_if_cmd_is_not_list(self):
        with pytest.raises(TypeError):
            async with open_process(command=self.str_cmd):
                pass

    async def test_runs_if_cmd_is_list(self):
        async with open_process(self.list_cmd) as process:
            assert process

    async def test_terminates_process_on_exception_during_yield(self):
        with anyio.fail_after(10):
            with pytest.raises(RuntimeError, match="boom"):
                async with open_process(
                    [sys.executable, "-c", "import time; time.sleep(60)"]
                ) as process:
                    raise RuntimeError("boom")

        assert process.returncode is not None
        assert process.returncode != 0

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal test")
    async def test_kills_sigterm_ignoring_process_on_exception_during_yield(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            prefect.utilities.processutils,
            "_PROCESS_TERMINATE_GRACE_PERIOD_SECONDS",
            0.2,
        )
        script = (
            "import signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); "
            "time.sleep(60)"
        )
        process = None
        with anyio.fail_after(10):
            with pytest.raises(RuntimeError, match="boom"):
                async with open_process(
                    [sys.executable, "-c", script],
                    stdout=subprocess.PIPE,
                ) as proc:
                    process = proc
                    assert proc.stdout is not None
                    chunk = await proc.stdout.receive()
                    assert b"ready" in chunk
                    raise RuntimeError("boom")

        assert process is not None
        assert process.returncode == -signal.SIGKILL

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal test")
    async def test_force_kills_sigterm_ignoring_process_on_cancellation(self):
        script = (
            "import signal, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); "
            "time.sleep(60)"
        )
        process = None
        with anyio.fail_after(10):
            with anyio.CancelScope() as cancel_scope:
                async with open_process(
                    [sys.executable, "-c", script],
                    stdout=subprocess.PIPE,
                ) as proc:
                    process = proc
                    assert proc.stdout is not None
                    chunk = await proc.stdout.receive()
                    assert b"ready" in chunk
                    cancel_scope.cancel()
                    await anyio.sleep(60)

        assert cancel_scope.cancelled_caught
        assert process is not None
        assert process.returncode == -signal.SIGKILL

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal test")
    async def test_kills_sigterm_ignoring_process_when_task_cancelled_during_grace_wait(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            prefect.utilities.processutils,
            "_PROCESS_TERMINATE_GRACE_PERIOD_SECONDS",
            30.0,
        )
        script = (
            "import signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); "
            "time.sleep(60)"
        )
        entering_cleanup = asyncio.Event()
        process = None

        async def run():
            nonlocal process
            async with open_process(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
            ) as proc:
                process = proc
                assert proc.stdout is not None
                chunk = await proc.stdout.receive()
                assert b"ready" in chunk
                entering_cleanup.set()
                raise RuntimeError("boom")

        task = asyncio.create_task(run())
        with anyio.fail_after(10):
            await entering_cleanup.wait()
            # Yield briefly so the task enters open_process's grace-period wait
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert process is not None
        assert process.returncode == -signal.SIGKILL

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal test")
    async def test_closes_stdin_before_grace_period_on_exception(self):
        script = (
            "import signal, sys, time\n"
            "got_term = False\n"
            "def on_term(sig, frame):\n"
            "    global got_term\n"
            "    got_term = True\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "print('ready', flush=True)\n"
            "while not got_term:\n"
            "    time.sleep(0.01)\n"
            "sys.stdin.read()\n"
            "sys.exit(0)\n"
        )
        process = None
        with anyio.fail_after(10):
            with pytest.raises(RuntimeError, match="boom"):
                async with open_process(
                    [sys.executable, "-c", script],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                ) as proc:
                    process = proc
                    assert proc.stdout is not None
                    chunk = await proc.stdout.receive()
                    assert b"ready" in chunk
                    raise RuntimeError("boom")

        assert process is not None
        assert process.returncode == 0

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal test")
    async def test_closes_stdout_pipe_when_child_writes_large_output_on_shutdown(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            prefect.utilities.processutils,
            "_PROCESS_TERMINATE_GRACE_PERIOD_SECONDS",
            0.2,
        )
        script = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "try:\n"
            "    sys.stdout.write('x' * 512_000)\n"
            "    sys.stdout.flush()\n"
            "except BrokenPipeError:\n"
            "    pass\n"
            "time.sleep(60)\n"
        )
        process = None
        with anyio.fail_after(10):
            with pytest.raises(RuntimeError, match="boom"):
                async with open_process(
                    [sys.executable, "-c", script],
                    stdout=subprocess.PIPE,
                ) as proc:
                    process = proc
                    assert proc.stdout is not None
                    chunk = await proc.stdout.receive()
                    assert b"ready" in chunk
                    raise RuntimeError("boom")

            # Also verify asyncio.subprocess.Process.wait() (used by AnyIO <4.14.2)
            # does not block on the unread stdout pipe.
            inner_process = getattr(process, "_process", None)
            if inner_process is not None:
                await inner_process.wait()

        assert process is not None
        assert process.returncode == -signal.SIGKILL

    @pytest.mark.windows
    async def test_windows_passes_argv_to_process_launcher(self, monkeypatch):
        command = [r"C:\Program Files\Python\python.exe", "-m", "prefect.engine"]

        mock_process = mock.AsyncMock()
        mock_process.terminate = mock.MagicMock()
        mock_open_process = mock.AsyncMock(return_value=mock_process)
        monkeypatch.setattr(
            prefect.utilities.processutils, "_open_anyio_process", mock_open_process
        )
        monkeypatch.setattr(prefect.utilities.processutils.sys, "platform", "win32")

        async with open_process(command):
            pass

        mock_open_process.assert_called_once_with(command)

    @pytest.mark.windows
    async def test_windows_passes_arguments_literally(self, monkeypatch, capsys):
        monkeypatch.setenv("PREFECT_PROCESS_TEST_VALUE", "expanded")
        arguments = ["%PREFECT_PROCESS_TEST_VALUE%", "with spaces", '"quoted"', ""]
        command = [
            sys.executable,
            "-c",
            "import json, sys; print(json.dumps(sys.argv[1:]))",
            *arguments,
        ]

        process = await run_process(command, stream_output=True)

        assert process.returncode == 0
        stdout, stderr = capsys.readouterr()
        assert json.loads(stdout) == arguments
        assert stderr == ""

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="CTRL_C_HANDLER is only defined in Windows",
    )
    @pytest.mark.windows
    async def test_adds_ctrl_c_handler_to_win32_process_group(self, monkeypatch):
        """
        If the process is a Windows process group, we need to add a handler for
        CTRL_C_EVENT to the process group so we can kill the process group
        when the user presses CTRL+C.
        """
        mock_ctrl_c_handler = mock.Mock()
        monkeypatch.setattr(
            prefect.utilities.processutils, "_win32_ctrl_handler", mock_ctrl_c_handler
        )
        mock_set_console_ctrl_handler = mock.Mock()
        monkeypatch.setattr(
            prefect.utilities.processutils.windll.kernel32,
            "SetConsoleCtrlHandler",
            mock_set_console_ctrl_handler,
        )

        mock_process = mock.AsyncMock()
        mock_process.terminate = mock.MagicMock()
        mock_open_process = mock.AsyncMock(return_value=mock_process)
        monkeypatch.setattr(
            prefect.utilities.processutils, "_open_anyio_process", mock_open_process
        )

        await prefect.utilities.processutils.run_process(
            self.list_cmd, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
        )
        mock_open_process.assert_called_once_with(
            self.list_cmd,
            stdout=mock.ANY,
            stderr=mock.ANY,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        mock_set_console_ctrl_handler.assert_called_once_with(mock_ctrl_c_handler, 1)
