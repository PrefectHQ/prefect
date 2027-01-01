import os
from collections.abc import AsyncIterator

import anyio
import pytest
from prefect_shell import commands
from prefect_shell.commands import (
    ShellOperation,
    _decode_output,
    _decode_stderr,
    _is_windows_powershell,
    _receive_lines,
    shell_run_command,
)

from prefect import flow


async def chunks(*items: bytes) -> AsyncIterator[bytes]:
    for item in items:
        yield item


@pytest.mark.parametrize(
    "shell,expected",
    [
        ("powershell", True),
        ("PowerShell.EXE", True),
        (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", True),
        ("C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe", True),
        ("pwsh", False),
        ("pwsh.exe", False),
        ("bash", False),
        (r"C:\powershell\bash.exe", False),
    ],
)
def test_is_windows_powershell(shell: str, expected: bool):
    assert _is_windows_powershell(shell) is expected


@pytest.mark.parametrize("fallback", ["cp437", "cp932"])
def test_decode_output_reads_utf8_whatever_the_fallback(fallback: str):
    text = "café あ\r\n"
    assert _decode_output(text.encode(), fallback) == text


@pytest.mark.parametrize(
    "fallback,text",
    [("cp437", "café\r\n"), ("cp1252", "café\r\n"), ("cp932", "あいう\r\n")],
)
def test_decode_output_falls_back_for_invalid_utf8(fallback: str, text: str):
    assert _decode_output(text.encode(fallback), fallback) == text


def test_decode_output_decides_line_by_line():
    data = "café\r\n".encode() + "café\r\n".encode("cp437") + b"plain\r\n"
    assert _decode_output(data, "cp437") == "café\r\ncafé\r\nplain\r\n"


@pytest.mark.parametrize(
    "data",
    ["café: not found".encode(), "café: not found".encode("cp437")],
)
def test_decode_stderr_keeps_an_unterminated_line_whole(data: bytes):
    assert _decode_stderr(data, "cp437", complete=True) == "café: not found"


def test_decode_stderr_decides_line_by_line():
    data = "café\r\n".encode("cp437") + "あ\r\n".encode() + "é".encode("cp437")
    assert _decode_stderr(data, "cp437", complete=True) == "café\r\nあ\r\né"


@pytest.mark.parametrize(
    "data,expected",
    [
        ("x\r\ncafé".encode()[:-1], "x\r\ncaf"),
        ("x\r\ncafé".encode("cp437"), "x\r\ncafé"),
    ],
)
def test_decode_stderr_leaves_out_a_character_cut_by_the_deadline(
    data: bytes, expected: str
):
    assert _decode_stderr(data, "cp437", complete=False) == expected


@pytest.mark.parametrize("encoding", ["utf-8", "cp932"])
async def test_receive_lines_character_split_across_chunks(encoding: str):
    text = "あいう\r\nえお\r\n"
    data = text.encode(encoding)
    for split in range(1, len(data)):
        source = chunks(data[:split], data[split:])
        received = [part async for part in _receive_lines(source, "cp932")]
        assert "".join(received) == text


async def test_receive_lines_decides_each_line_once_it_ends():
    source = chunks(b"one\ntw", "o\ncafé\nfo".encode("cp437"), b"ur")
    received = [text async for text in _receive_lines(source, "cp437")]
    assert received == ["one\ntw", "o\ncafé\nfo", "ur"]


@pytest.mark.parametrize("fallback,text", [("cp437", "café "), ("cp932", "あい ")])
async def test_receive_lines_streams_output_without_newlines(fallback: str, text: str):
    # Output from `Write-Host -NoNewline` or a progress line redrawn with `\r`
    # is received while the command still runs, not at the next newline.
    resume = anyio.Event()

    async def source() -> AsyncIterator[bytes]:
        yield text.encode(fallback)
        yield b"ready\r"
        await resume.wait()
        yield b"done"

    received = _receive_lines(source(), fallback)
    with anyio.fail_after(5):
        assert await received.__anext__() == text
        assert await received.__anext__() == "ready\r"
    resume.set()
    assert [part async for part in received] == ["done"]


async def test_receive_lines_streams_the_ascii_start_of_a_line():
    data = "é".encode()
    source = chunks(b"a" * 4096 + data[:1], data[1:] + b"b" * 4096, b"\n")
    received = [text async for text in _receive_lines(source, "cp437")]
    assert received == ["a" * 4096, "é" + "b" * 4096 + "\n"]


@pytest.mark.parametrize(
    "data",
    [
        # cp437 "├⌐é\n": its first two bytes alone are UTF-8 "é".
        b"\xc3\xa9\x82\n",
        b"\xc3\xa9\x82",
        "x├⌐é\r\n".encode("cp437") + "yé\r\n".encode(),
    ],
)
async def test_receive_lines_decodes_a_split_line_like_a_whole_one(data: bytes):
    expected = _decode_output(data, "cp437")
    for split in range(1, len(data)):
        source = chunks(data[:split], data[split:])
        received = [text async for text in _receive_lines(source, "cp437")]
        assert "".join(received) == expected, split


async def test_receive_lines_streams_non_ascii_text_when_output_pauses(
    monkeypatch: pytest.MonkeyPatch,
):
    # `Write-Host -NoNewline 'é'; Start-Sleep 60` with UTF-8 output: the text
    # is logged once the command pauses, not when the line ends.
    monkeypatch.setattr("prefect_shell.commands._UNDECIDED_FLUSH_SECONDS", 0.01)
    resume = anyio.Event()

    async def source() -> AsyncIterator[bytes]:
        yield "a é".encode()
        await resume.wait()
        yield " ü\n".encode()

    received = _receive_lines(source(), "cp437")
    with anyio.fail_after(5):
        assert await received.__anext__() == "a "
        assert await received.__anext__() == "é"
    resume.set()
    assert [part async for part in received] == [" ü\n"]


@pytest.mark.parametrize("pause", [False, True])
async def test_receive_lines_keeps_an_incomplete_character_undecided_when_output_pauses(
    monkeypatch: pytest.MonkeyPatch, pause: bool
):
    # `Write-Host -NoNewline 'café'` in cp1252: b"\xe9" could still start a
    # UTF-8 character, so a pause must not commit the line to UTF-8.
    monkeypatch.setattr("prefect_shell.commands._UNDECIDED_FLUSH_SECONDS", 0.01)
    resume = anyio.Event()

    async def source() -> AsyncIterator[bytes]:
        yield "café".encode("cp1252")
        if pause:
            await anyio.sleep(0.1)
        await resume.wait()
        yield b"\r\n"

    received = _receive_lines(source(), "cp1252")
    with anyio.fail_after(5):
        assert await received.__anext__() == "café"[:-1]
    resume.set()
    assert "".join([part async for part in received]) == "é\r\n"


@pytest.fixture
def split_output(monkeypatch: pytest.MonkeyPatch):
    # Stdout arrives in two parts, as `_receive_lines` streams an unfinished
    # line without its last character while that character is undecided.
    receive_text = commands._receive_text

    async def fragments(source: object) -> AsyncIterator[str]:
        if "".join([text async for text in receive_text(source)]):
            yield "café"[:-1]
            yield "é\n"

    monkeypatch.setattr(commands, "_receive_text", fragments)


@pytest.mark.usefixtures("split_output")
async def test_shell_run_command_joins_a_line_streamed_in_parts():
    @flow
    async def test_flow() -> list[str] | str:
        return await shell_run_command(command="echo x", return_all=True)

    assert await test_flow() == ["café"]


@pytest.mark.usefixtures("split_output")
async def test_shell_operation_joins_a_line_streamed_in_parts():
    async with ShellOperation(commands=["echo x"]) as op:
        process = await op.atrigger()
        await process.await_for_completion()
        assert await process.afetch_result() == ["café"]


async def test_shell_operation_returns_ended_lines_while_running(
    monkeypatch: pytest.MonkeyPatch,
):
    # Stdout ends a line and starts the next in one part, then pauses.
    resume = anyio.Event()
    receive_text = commands._receive_text

    async def fragments(source: object) -> AsyncIterator[str]:
        if "".join([text async for text in receive_text(source)]):
            yield "first\nworking"
            await resume.wait()
            yield "\n"

    monkeypatch.setattr(commands, "_receive_text", fragments)
    async with ShellOperation(commands=["echo x"]) as op:
        process = await op.atrigger()
        async with anyio.create_task_group() as tg:
            tg.start_soon(process.await_for_completion)
            with anyio.fail_after(5):
                while not await process.afetch_result():
                    await anyio.sleep(0.01)
            assert await process.afetch_result() == ["first"]
            resume.set()
        assert await process.afetch_result() == ["first", "working"]


@pytest.fixture
def output_with_empty_line(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
):
    # One part ends two lines, one of them empty, and starts the next.
    receive_text = commands._receive_text
    sep = request.param

    async def fragments(source: object) -> AsyncIterator[str]:
        if "".join([text async for text in receive_text(source)]):
            yield f"first{sep}{sep}la"
            yield f"st{sep}"

    monkeypatch.setattr(commands, "_receive_text", fragments)


# `shell_run_command` splits lines at "\n", `ShellOperation` at `os.linesep`.
@pytest.mark.parametrize("output_with_empty_line", ["\n"], indirect=True)
@pytest.mark.usefixtures("output_with_empty_line")
async def test_shell_run_command_keeps_an_empty_line_in_a_part():
    @flow
    async def test_flow() -> list[str] | str:
        return await shell_run_command(command="echo x", return_all=True)

    assert await test_flow() == ["first", "", "last"]


@pytest.mark.parametrize("output_with_empty_line", [os.linesep], indirect=True)
@pytest.mark.usefixtures("output_with_empty_line")
async def test_shell_operation_keeps_an_empty_line_in_a_part():
    async with ShellOperation(commands=["echo x"]) as op:
        process = await op.atrigger()
        await process.await_for_completion()
        assert await process.afetch_result() == ["first", "", "last"]


@pytest.fixture
def output_with_padded_line(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
):
    # One part ends a line with trailing spaces and starts the next.
    receive_text = commands._receive_text
    sep = request.param

    async def fragments(source: object) -> AsyncIterator[str]:
        if "".join([text async for text in receive_text(source)]):
            yield f"first  {sep}la"
            yield f"st{sep}"

    monkeypatch.setattr(commands, "_receive_text", fragments)


@pytest.mark.parametrize("output_with_padded_line", ["\n"], indirect=True)
@pytest.mark.usefixtures("output_with_padded_line")
async def test_shell_run_command_keeps_trailing_spaces_before_more_output():
    @flow
    async def test_flow() -> list[str] | str:
        return await shell_run_command(command="echo x", return_all=True)

    assert await test_flow() == ["first  ", "last"]


@pytest.mark.parametrize("output_with_padded_line", [os.linesep], indirect=True)
@pytest.mark.usefixtures("output_with_padded_line")
async def test_shell_operation_keeps_trailing_spaces_before_more_output():
    async with ShellOperation(commands=["echo x"]) as op:
        process = await op.atrigger()
        await process.await_for_completion()
        assert await process.afetch_result() == ["first  ", "last"]
