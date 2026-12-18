import asyncio
import logging
import os
import re
import sys
from pathlib import Path
from typing import Union
from unittest.mock import AsyncMock
from uuid import UUID

import anyio
import pytest
from prefect_shell.commands import ShellOperation, shell_run_command

from prefect import flow
from prefect.client.orchestration import get_client
from prefect.client.schemas.filters import LogFilter, LogFilterFlowRunId
from prefect.context import get_run_context
from prefect.logging.handlers import APILogHandler
from prefect.settings import PREFECT_LOGGING_TO_API_ENABLED, temporary_settings

if sys.platform == "win32":
    pytest.skip(reason="see test_commands_windows.py", allow_module_level=True)


async def wait_for_flow_run_logs(
    flow_run_id: UUID, expected_count: int
) -> list[object]:
    for _ in range(30):
        async with get_client() as client:
            logs = await client.read_logs(
                log_filter=LogFilter(
                    flow_run_id=LogFilterFlowRunId(any_=[flow_run_id]),
                )
            )
        if len(logs) >= expected_count:
            return logs
        await asyncio.sleep(0.1)

    return logs


@pytest.mark.usefixtures("prefect_task_runs_caplog")
async def test_shell_run_command_error():
    @flow
    async def test_flow():
        return await shell_run_command(command="ls this/is/invalid")

    match = "No such file or directory"
    with pytest.raises(RuntimeError, match=match):
        await test_flow()


async def test_shell_run_command(prefect_task_runs_caplog: pytest.LogCaptureFixture):
    prefect_task_runs_caplog.set_level(logging.INFO)
    echo_msg = "_THIS_ IS WORKING!!!!"

    @flow
    async def test_flow():
        return await shell_run_command(command=f"echo {echo_msg}")

    assert (await test_flow()) == echo_msg
    assert echo_msg in prefect_task_runs_caplog.text


async def test_shell_run_command_stream_level(
    prefect_task_runs_caplog: pytest.LogCaptureFixture,
):
    prefect_task_runs_caplog.set_level(logging.WARNING)
    echo_msg = "_THIS_ IS WORKING!!!!"

    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(
            command=f"echo {echo_msg}",
            stream_level=logging.WARNING,
        )

    assert (await test_flow()) == echo_msg
    assert echo_msg in prefect_task_runs_caplog.text


async def test_shell_run_command_helper_command():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="pwd", helper_command="cd $HOME")

    assert (await test_flow()) == os.path.expandvars("$HOME")


async def test_shell_run_command_cwd():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="pwd", cwd=Path.home())

    assert (await test_flow()) == os.fspath(Path.home())


async def test_shell_run_command_return_all():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(
            command="echo work! && echo yes!", return_all=True
        )

    assert (await test_flow()) == ["work!", "yes!"]


async def test_shell_run_command_return_all_keeps_lines_whole():
    line = "A" * 12 + "B" * 14 + "C" * 15 + "D" * 45

    @flow
    async def test_flow() -> Union[list[str], str]:
        # 139 KB of output arrives in several reads that end mid-line
        return await shell_run_command(
            command=f"yes {line} | head -1600", return_all=True
        )

    assert (await test_flow()) == [line] * 1600


async def test_shell_run_command_return_all_keeps_blank_lines_and_spaces():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(
            command="printf 'first  \\n\\nlast'", return_all=True
        )

    assert (await test_flow()) == ["first  ", "", "last"]


async def test_shell_run_command_drops_blank_lines_at_end():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="printf 'a\\n\\n'")

    assert (await test_flow()) == "a"


async def test_shell_run_command_strips_trailing_spaces_of_last_line():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="printf 'hi  \\n'")

    assert (await test_flow()) == "hi"


async def test_shell_run_command_logs_a_long_line_apart_from_the_next_line(
    prefect_task_runs_caplog: pytest.LogCaptureFixture,
):
    prefect_task_runs_caplog.set_level(logging.INFO)
    line = "x" * 200_000

    @flow
    async def test_flow() -> Union[list[str], str]:
        # The long line takes several reads; the last one also holds "after"
        return await shell_run_command(
            command=f"printf '%s\\nafter\\n' {line}", return_all=True
        )

    assert (await test_flow()) == [line, "after"]
    messages = [r.getMessage() for r in prefect_task_runs_caplog.records]
    assert any(message == "after\n" for message in messages)


async def test_shell_run_command_does_not_log_blank_lines(
    prefect_task_runs_caplog: pytest.LogCaptureFixture,
):
    prefect_task_runs_caplog.set_level(logging.INFO)

    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(
            command="printf 'a\\n\\n  \\nb\\n'", return_all=True
        )

    assert (await test_flow()) == ["a", "", "  ", "b"]
    messages = [
        r.getMessage()
        for r in prefect_task_runs_caplog.records
        if r.getMessage().strip(" \n") in {"a", "", "b"}
    ]
    assert messages == ["a\n", "b\n"]


_ONE_WRITE_LONG_LINE_THEN_AFTER = (
    f"{sys.executable} -c \"import os; os.write(1, b'x' * 30000 + b'\\nafter\\n')\""
)


async def test_shell_run_command_logs_lines_of_one_read_apart(
    prefect_task_runs_caplog: pytest.LogCaptureFixture,
):
    prefect_task_runs_caplog.set_level(logging.INFO)
    line = "x" * 30_000

    @flow
    async def test_flow() -> Union[list[str], str]:
        # One write, so the long line and "after" arrive in the same read
        return await shell_run_command(
            command=_ONE_WRITE_LONG_LINE_THEN_AFTER, return_all=True
        )

    assert (await test_flow()) == [line, "after"]
    messages = [r.getMessage() for r in prefect_task_runs_caplog.records]
    assert "after\n" in messages
    assert line + "\n" in messages


async def test_shell_run_command_no_output():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="sleep 1")

    assert (await test_flow()) == ""


async def test_shell_run_command_uses_current_env():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="echo $HOME")

    assert (await test_flow()) == os.environ["HOME"]


async def test_shell_run_command_update_current_env():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(
            command="echo $HOME && echo $TEST_VAR",
            env={"TEST_VAR": "test value"},
            return_all=True,
        )

    result = await test_flow()
    assert result[0] == os.environ["HOME"]
    assert result[1] == "test value"


async def test_shell_run_command_large_stderr_does_not_hang():
    @flow
    async def test_flow() -> Union[list[str], str]:
        # 1.2 MB of stderr, far more than an OS pipe buffer holds
        return await shell_run_command(
            command="yes error | head -n 200000 >&2 && echo done"
        )

    assert await asyncio.wait_for(test_flow(), timeout=30) == "done"


async def test_shell_run_command_returns_while_background_process_holds_stderr():
    @flow
    async def test_flow() -> Union[list[str], str]:
        # The background sleep inherits stderr and keeps it open after the
        # shell exits
        return await shell_run_command(command="sleep 30 >/dev/null & echo done")

    assert await asyncio.wait_for(test_flow(), timeout=10) == "done"


async def test_shell_run_command_error_while_background_process_holds_stderr():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(
            command="sleep 30 >/dev/null & echo oops >&2; exit 1"
        )

    with pytest.raises(RuntimeError, match="oops"):
        await asyncio.wait_for(test_flow(), timeout=10)


async def test_shell_run_command_error_keeps_only_the_end_of_large_stderr(
    monkeypatch: pytest.MonkeyPatch,
):
    # An odd limit makes the kept bytes start inside a two-byte "é"
    monkeypatch.setattr("prefect_shell.commands._STDERR_MAX_BYTES", 1001)

    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="yes é | head -n 5000 >&2; exit 3")

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(test_flow(), timeout=30)
    assert str(exc_info.value) == (
        "Command failed with exit code 3:\n" + "\n" + "é\n" * 333
    )


async def test_shell_run_command_error_when_stderr_drain_ends_inside_a_character():
    @flow
    async def test_flow() -> Union[list[str], str]:
        # A background process writes the first byte of "é", then the second
        # one only after the stderr drain window has ended
        return await shell_run_command(
            command="(printf 'oops \\xc3'; sleep 3; printf '\\xa9\\n') >&2 & exit 3"
        )

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(test_flow(), timeout=10)
    assert str(exc_info.value) == "Command failed with exit code 3:\noops "


async def test_shell_run_command_error_when_stderr_ends_inside_a_character():
    @flow
    async def test_flow() -> Union[list[str], str]:
        # stderr ends with the first two bytes of the three-byte "€"
        return await shell_run_command(command="printf 'oops \\xe2\\x82' >&2; exit 3")

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(test_flow(), timeout=10)
    assert str(exc_info.value) == "Command failed with exit code 3:\noops \ufffd"


@pytest.fixture
def failing_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make reading the command's stderr yield one chunk and then fail."""
    open_process = anyio.open_process

    async def read_then_fail():
        yield b"partial "
        raise OSError("stderr read failed")

    class ProcessWithFailingStderr:
        def __init__(self, process):
            self._process = process
            self.stderr = read_then_fail()

        def __getattr__(self, name):
            return getattr(self._process, name)

        async def __aenter__(self):
            await self._process.__aenter__()
            return self

        async def __aexit__(self, *exc_info):
            return await self._process.__aexit__(*exc_info)

    async def open_process_with_failing_stderr(*args, **kwargs):
        return ProcessWithFailingStderr(await open_process(*args, **kwargs))

    monkeypatch.setattr(
        "prefect_shell.commands.anyio.open_process", open_process_with_failing_stderr
    )


@pytest.mark.usefixtures("failing_stderr")
async def test_shell_run_command_error_when_reading_stderr_fails():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="echo out; exit 3")

    with pytest.raises(RuntimeError) as exc_info:
        await asyncio.wait_for(test_flow(), timeout=10)
    assert str(exc_info.value) == "Command failed with exit code 3:\npartial "
    assert isinstance(exc_info.value.__cause__, OSError)


@pytest.mark.usefixtures("failing_stderr")
async def test_shell_run_command_raises_stderr_read_error_of_successful_command():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="echo ok")

    with pytest.raises(OSError, match="stderr read failed"):
        await asyncio.wait_for(test_flow(), timeout=10)


@pytest.mark.usefixtures("failing_stderr")
async def test_shell_run_command_cancellation_after_stderr_read_error():
    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(command="sleep 3")

    task = asyncio.ensure_future(test_flow())
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)
    assert task.cancelled()


class AsyncIter:
    def __init__(self, items: list[str]):
        self.items = items

    async def __aiter__(self):
        for item in self.items:
            yield item


@pytest.mark.parametrize("shell", [None, "bash", "zsh"])
async def test_shell_run_command_override_shell(
    shell: Union[str, None], monkeypatch: pytest.MonkeyPatch
):
    open_process_mock = AsyncMock()
    stdout_mock = AsyncMock()
    stdout_mock.receive.side_effect = lambda: b"received"
    open_process_mock.return_value.__aenter__.return_value = AsyncMock(
        stdout=stdout_mock
    )
    open_process_mock.return_value.__aenter__.return_value.returncode = 0
    monkeypatch.setattr("anyio.open_process", open_process_mock)
    monkeypatch.setattr("prefect_shell.commands.TextReceiveStream", AsyncIter)

    @flow
    async def test_flow() -> Union[list[str], str]:
        return await shell_run_command(
            command="echo 'testing'",
            shell=shell,
        )

    await test_flow()
    assert open_process_mock.call_args_list[0][0][0][0] == (shell or "bash")


class TestShellOperation:
    async def execute(
        self, op: ShellOperation, method: str
    ) -> Union[list[str], str, None]:
        if method == "run":
            return await op.run()
        elif method == "trigger":
            proc = await op.trigger()
            await proc.wait_for_completion()
            return await proc.fetch_result()

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_error(self, method: str):
        op = ShellOperation(commands=["ls this/is/invalid"])
        with pytest.raises(RuntimeError, match="return code"):
            await self.execute(op, method)

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture, method: str
    ):
        # Set the log level to INFO explicitly
        prefect_task_runs_caplog.set_level(logging.INFO)

        op = ShellOperation(commands=["echo 'testing\nthe output'", "echo good"])
        assert await self.execute(op, method) == ["testing", "the output", "good"]

        # Filter for only INFO-level shell logs
        log_messages = [
            r.message
            for r in prefect_task_runs_caplog.records
            if r.levelno >= logging.INFO
            and r.name in {"prefect.ShellOperation", "prefect.ShellProcess"}
        ]
        stream_messages = [m for m in log_messages if "stream output:" in m]
        assert any("triggered with 2 commands running" in m for m in log_messages)
        assert any("testing" in m for m in stream_messages)
        assert any("the output" in m for m in stream_messages)
        assert any("good" in m for m in stream_messages)
        assert any("completed with return code 0" in m for m in log_messages)

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output_keeps_lines_whole(self, method: str):
        line = "A" * 12 + "B" * 14 + "C" * 15 + "D" * 45
        # 139 KB of output arrives in several reads that end mid-line
        op = ShellOperation(commands=[f"yes {line} | head -1600"], stream_output=False)
        assert await self.execute(op, method) == [line] * 1600

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output_keeps_blank_lines_and_spaces(self, method: str):
        op = ShellOperation(
            commands=["printf 'first  \\n\\nlast'"], stream_output=False
        )
        assert await self.execute(op, method) == ["first  ", "", "last"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output_drops_blank_lines_at_end(self, method: str):
        op = ShellOperation(commands=["printf 'a\\n\\n'"], stream_output=False)
        assert await self.execute(op, method) == ["a"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output_strips_trailing_spaces_of_last_line(self, method: str):
        op = ShellOperation(commands=["printf 'hi  \\n'"], stream_output=False)
        assert await self.execute(op, method) == ["hi"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output_strips_each_streams_last_line_in_order(self, method: str):
        op = ShellOperation(
            commands=[
                "printf 'a  \\n'; sleep 0.3; printf 'b\\n' >&2; sleep 0.3;"
                " printf 'c  \\n' >&2"
            ],
            stream_output=False,
        )
        assert await self.execute(op, method) == ["a", "b", "c"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output_keeps_blank_lines_in_order(self, method: str):
        op = ShellOperation(
            commands=[
                "printf 'a\\n\\n'; sleep 0.3; printf 'b\\n' >&2; sleep 0.3;"
                " printf 'c\\n\\n'; sleep 0.3; printf 'd  \\n' >&2"
            ],
            stream_output=False,
        )
        assert await self.execute(op, method) == ["a", "", "b", "c", "d"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_output_strips_a_stream_that_ends_first(self, method: str):
        op = ShellOperation(
            commands=[
                "printf 'a\\n\\n'; sleep 0.3; printf 'b  \\n\\n' >&2; sleep 0.3;"
                " exec 1>&-; sleep 0.3"
            ],
            stream_output=False,
        )
        assert await self.execute(op, method) == ["a", "b"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_stream_output(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture, method: str
    ):
        # If stream_output is False, there should be output,
        # but no logs from the shell process
        prefect_task_runs_caplog.set_level(logging.INFO)  # Only capture INFO logs

        op = ShellOperation(
            commands=["echo 'testing\nthe output'", "echo good"], stream_output=False
        )
        assert await self.execute(op, method) == ["testing", "the output", "good"]
        records = [
            r
            for r in prefect_task_runs_caplog.records
            if r.levelno >= logging.INFO
            and r.name in {"prefect.ShellOperation", "prefect.ShellProcess"}
        ]
        assert len(records) == 2
        assert any("triggered with 2 commands running" in r.message for r in records)
        assert any("completed with return code 0" in r.message for r in records)

    async def test_logs_lines_of_one_read_apart(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture
    ):
        prefect_task_runs_caplog.set_level(logging.INFO)
        line = "x" * 30_000
        op = ShellOperation(commands=[_ONE_WRITE_LONG_LINE_THEN_AFTER], log_prefix=None)
        assert await op.arun() == [line, "after"]
        messages = [r.getMessage() for r in prefect_task_runs_caplog.records]
        assert "after" in messages
        assert line in messages

    async def test_does_not_log_blank_lines(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture
    ):
        prefect_task_runs_caplog.set_level(logging.INFO)
        op = ShellOperation(commands=["printf 'a\\n\\n  \\nb\\n'"], log_prefix=None)
        assert await op.arun() == ["a", "", "  ", "b"]
        messages = [
            r.getMessage()
            for r in prefect_task_runs_caplog.records
            if r.getMessage() in {"a", "", "  ", "b"}
        ]
        assert messages == ["a", "b"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_current_env(self, method: str):
        op = ShellOperation(commands=["echo $HOME"])
        assert await self.execute(op, method) == [os.environ["HOME"]]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_updated_env(self, method: str):
        op = ShellOperation(commands=["echo $HOME"], env={"HOME": "test_home"})
        assert await self.execute(op, method) == ["test_home"]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_cwd(self, method: str):
        op = ShellOperation(commands=["pwd"], working_dir=Path.home())
        assert await self.execute(op, method) == [os.fspath(Path.home())]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    @pytest.mark.parametrize("shell", [None, "bash", "zsh", "BASH", "ZSH"])
    async def test_updated_shell(
        self, monkeypatch: pytest.MonkeyPatch, method: str, shell: Union[str, None]
    ):
        open_process_mock = AsyncMock(name="open_process")
        stdout_mock = AsyncMock(name="stdout_mock")
        stdout_mock.receive.side_effect = lambda: b"received"
        open_process_mock.return_value.__aenter__.return_value = AsyncMock(
            stdout=stdout_mock
        )
        open_process_mock.return_value.returncode = 0
        monkeypatch.setattr("anyio.open_process", open_process_mock)
        monkeypatch.setattr("prefect_shell.commands.TextReceiveStream", AsyncIter)

        op = ShellOperation(commands=["pwd"], shell=shell, working_dir=Path.home())
        await self.execute(op, method)
        assert open_process_mock.call_args_list[0][0][0][0] == (shell or "bash").lower()

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_select_powershell(
        self, monkeypatch: pytest.MonkeyPatch, method: str
    ):
        open_process_mock = AsyncMock(name="open_process")
        stdout_mock = AsyncMock(name="stdout_mock")
        stdout_mock.receive.side_effect = lambda: b"received"
        open_process_mock.return_value.__aenter__.return_value = AsyncMock(
            stdout=stdout_mock
        )
        open_process_mock.return_value.returncode = 0
        monkeypatch.setattr("anyio.open_process", open_process_mock)
        monkeypatch.setattr("prefect_shell.commands.TextReceiveStream", AsyncIter)

        await self.execute(
            ShellOperation(commands=["echo 'hey'"], extension=".ps1"), method
        )
        assert open_process_mock.call_args_list[0][0][0][0] == "powershell"

    async def test_context_manager(self):
        async with ShellOperation(commands=["echo 'testing'"]) as op:
            proc = await op.trigger()
            await proc.wait_for_completion()
            await proc.fetch_result() == ["testing"]

    def test_sync_context_manager(self):
        with ShellOperation(commands=["echo 'testing'"]) as op:
            proc = op.trigger()
            proc.wait_for_completion()
            proc.fetch_result() == ["testing"]

    def test_sync_streaming_output(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture
    ):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/20680.

        Verifies that sync wait_for_completion streams output line-by-line
        rather than buffering all output until the process exits.
        With the old communicate()-based implementation, all output was
        emitted as a single log record after the process completed.
        """
        prefect_task_runs_caplog.set_level(logging.INFO)

        with ShellOperation(commands=["echo line1", "echo line2", "echo line3"]) as op:
            proc = op.trigger()
            proc.wait_for_completion()
            result = proc.fetch_result()

        assert result == ["line1", "line2", "line3"]

        stream_records = [
            r
            for r in prefect_task_runs_caplog.records
            if r.levelno >= logging.INFO and "stream output" in r.message
        ]
        assert len(stream_records) == 3, (
            "Each line should produce its own log record (not one buffered record)"
        )
        assert "line1" in stream_records[0].message
        assert "line2" in stream_records[1].message
        assert "line3" in stream_records[2].message

    def test_sync_streaming_stderr_output(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture
    ):
        prefect_task_runs_caplog.set_level(logging.INFO)

        with ShellOperation(
            commands=["echo out1", "echo err1 >&2", "echo out2", "echo err2 >&2"]
        ) as op:
            proc = op.trigger()
            proc.wait_for_completion()
            result = proc.fetch_result()

        assert result == ["out1", "out2"]

        stream_records = [
            r
            for r in prefect_task_runs_caplog.records
            if r.levelno >= logging.INFO and "stream output" in r.message
        ]
        stderr_records = [
            r
            for r in prefect_task_runs_caplog.records
            if r.levelno >= logging.INFO and "stderr" in r.message
        ]

        assert len(stream_records) == 2
        assert len(stderr_records) == 2
        assert any("out1" in r.message for r in stream_records)
        assert any("out2" in r.message for r in stream_records)
        assert any("err1" in r.message for r in stderr_records)
        assert any("err2" in r.message for r in stderr_records)

    def _shell_process_messages(self, caplog: pytest.LogCaptureFixture) -> list[str]:
        return [
            r.message
            for r in caplog.records
            if r.levelno >= logging.INFO and r.name == "prefect.ShellProcess"
        ]

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_log_prefix_default(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture, method: str
    ):
        prefect_task_runs_caplog.set_level(logging.INFO)

        op = ShellOperation(commands=["echo hello", "echo oops >&2"])
        await self.execute(op, method)

        messages = self._shell_process_messages(prefect_task_runs_caplog)
        assert any(
            m.startswith("PID ") and m.endswith(f"stream output:{os.linesep}hello")
            for m in messages
        )
        assert any(
            m.startswith("PID ") and m.endswith(f":{os.linesep}oops") for m in messages
        )

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_log_prefix_none_logs_raw_output(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture, method: str
    ):
        prefect_task_runs_caplog.set_level(logging.INFO)

        op = ShellOperation(commands=["echo hello", "echo oops >&2"], log_prefix=None)
        await self.execute(op, method)

        messages = self._shell_process_messages(prefect_task_runs_caplog)
        assert "hello" in messages
        assert "oops" in messages
        assert not any("stream output" in m or "stderr" in m for m in messages)

    @pytest.mark.parametrize("method", ["run", "trigger"])
    async def test_log_prefix_custom_template(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture, method: str
    ):
        prefect_task_runs_caplog.set_level(logging.INFO)

        op = ShellOperation(
            commands=["echo hello", "echo oops >&2"], log_prefix="[{pid}] {label} | "
        )
        await self.execute(op, method)

        messages = self._shell_process_messages(prefect_task_runs_caplog)
        assert any(re.fullmatch(r"\[\d+\] stream output \| hello", m) for m in messages)
        assert any(re.fullmatch(r"\[\d+\] stderr \| oops", m) for m in messages)

    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    async def test_log_prefix_newlines_use_platform_linesep(
        self, prefect_task_runs_caplog: pytest.LogCaptureFixture, newline: str
    ):
        prefect_task_runs_caplog.set_level(logging.INFO)

        op = ShellOperation(commands=["echo hello"], log_prefix=f"[{{pid}}]{newline}")
        await op.run()

        messages = self._shell_process_messages(prefect_task_runs_caplog)
        assert any(
            re.fullmatch(rf"\[\d+\]{re.escape(os.linesep)}hello", m) for m in messages
        )

    async def test_sync_streaming_output_is_sent_to_api(self):
        with temporary_settings(updates={PREFECT_LOGGING_TO_API_ENABLED: True}):

            @flow
            def test_flow() -> UUID:
                ShellOperation(
                    commands=[
                        "echo out1",
                        "echo err1 >&2",
                        "echo out2",
                        "echo err2 >&2",
                    ]
                ).run()
                return get_run_context().flow_run.id

            flow_run_id = test_flow()
            await APILogHandler.aflush()
            logs = await wait_for_flow_run_logs(flow_run_id, expected_count=6)

        messages = {log.message for log in logs}
        assert any(
            "PID" in message and "stream output:" in message for message in messages
        )
        assert any("out1" in message for message in messages)
        assert any("out2" in message for message in messages)
        assert any("PID" in message and "stderr:" in message for message in messages)
        assert any("err1" in message for message in messages)
        assert any("err2" in message for message in messages)


class TestShellOperationProcessGroup:
    """Tests that ShellOperation subprocesses are isolated in their own process
    group so that cleanup kills the whole process tree, not just the shell
    (see GH #20979)."""

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    async def test_async_subprocess_is_own_session_leader(self, tmp_path: Path):
        """The spawned shell should be a session leader so its whole process
        tree can be signalled together."""
        op = ShellOperation(commands=["sleep 30"])
        async with op:
            proc = await op.atrigger()
            try:
                assert os.getsid(proc.pid) == proc.pid, (
                    f"Expected subprocess {proc.pid} to be its own session leader; "
                    f"got sid={os.getsid(proc.pid)}"
                )
            finally:
                proc._process.terminate()
                await proc._process.wait()

    def test_sync_subprocess_is_own_session_leader(self):
        """The sync `trigger()` path should also place the shell in a new session."""
        op = ShellOperation(commands=["sleep 30"])
        with op:
            proc = op.trigger()
            try:
                assert os.getsid(proc.pid) == proc.pid, (
                    f"Expected subprocess {proc.pid} to be its own session leader; "
                    f"got sid={os.getsid(proc.pid)}"
                )
            finally:
                proc._process.kill()
                proc._process.wait()

    async def test_aclose_terminates_descendant_processes(self, tmp_path: Path):
        """Closing the operation must terminate any descendants the shell spawned,
        not just the direct shell process (regression for GH #20979)."""
        pid_file = tmp_path / "child.pid"
        op = ShellOperation(
            commands=[f"sleep 120 & echo $! > {pid_file}; wait"],
        )
        async with op:
            proc = await op.atrigger()

            # Wait for the inner `sleep` to spawn and record its PID.
            for _ in range(50):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                await asyncio.sleep(0.1)
            else:
                proc._process.terminate()
                pytest.fail("inner sleep process did not start in time")

            child_pid = int(pid_file.read_text().strip())
            assert self._pid_alive(child_pid), "sleep process should be running"

        # After exiting the context, the shell's descendants must be gone.
        for _ in range(50):
            if not self._pid_alive(child_pid):
                break
            await asyncio.sleep(0.1)
        assert not self._pid_alive(child_pid), (
            f"inner sleep (pid={child_pid}) was orphaned after aclose()"
        )

    def test_sync_close_terminates_descendant_processes(self, tmp_path: Path):
        """Exiting the sync context manager after `trigger()` must terminate the
        shell's descendants, not just the shell itself (regression for GH #20979).
        """
        import time as _time

        pid_file = tmp_path / "child.pid"
        op = ShellOperation(
            commands=[f"sleep 120 & echo $! > {pid_file}; wait"],
        )
        with op:
            op.trigger()
            for _ in range(50):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                _time.sleep(0.1)
            else:
                pytest.fail("inner sleep process did not start in time")

            child_pid = int(pid_file.read_text().strip())
            assert self._pid_alive(child_pid), "sleep process should be running"

        # After exiting the context manager, `close()` must have reclaimed the
        # full process tree, not just the shell.
        for _ in range(50):
            if not self._pid_alive(child_pid):
                break
            _time.sleep(0.1)
        assert not self._pid_alive(child_pid), (
            f"inner sleep (pid={child_pid}) was orphaned after context exit"
        )

    def test_sync_close_terminates_detached_child_after_shell_exits(
        self, tmp_path: Path
    ):
        """Even if the shell itself has already exited (e.g. it backgrounded a
        child and returned without `wait`), `close()` must still signal the
        process group so that detached descendants are reclaimed.
        """
        import time as _time

        pid_file = tmp_path / "child.pid"
        # Shell spawns `sleep 120` in the background and exits immediately,
        # leaving the sleep running in the same (new) process group.
        op = ShellOperation(
            commands=[f"sleep 120 & echo $! > {pid_file}; disown; exit 0"],
        )
        with op:
            proc = op.trigger()
            for _ in range(50):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                _time.sleep(0.1)
            else:
                pytest.fail("inner sleep process did not start in time")

            child_pid = int(pid_file.read_text().strip())
            assert self._pid_alive(child_pid), "sleep process should be running"

            # Wait for the shell itself to exit so `returncode` is populated
            # before context exit runs the cleanup callback.
            proc._process.wait(timeout=5)
            assert proc._process.returncode is not None

        for _ in range(50):
            if not self._pid_alive(child_pid):
                break
            _time.sleep(0.1)
        assert not self._pid_alive(child_pid), (
            f"detached child (pid={child_pid}) was orphaned after context exit"
        )
