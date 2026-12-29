from __future__ import annotations

import inspect
import logging
import sys
import time
import traceback
import uuid
import warnings
from contextlib import asynccontextmanager
from copy import copy
from types import TracebackType
from typing import TYPE_CHECKING, Any, Callable, Dict, TextIO, Type, cast

from pydantic import TypeAdapter
from pydantic_core import to_json
from rich.console import Console
from rich.highlighter import Highlighter, NullHighlighter
from rich.segment import Segment, Segments
from rich.theme import Theme
from rich.traceback import Traceback
from typing_extensions import Self

from prefect._internal.concurrency.api import create_call, from_sync
from prefect._internal.concurrency.event_loop import get_running_loop
from prefect._internal.concurrency.services import BatchedQueueService
from prefect._internal.concurrency.threads import in_global_loop
from prefect.client.base import ServerType, determine_server_type
from prefect.client.orchestration import get_client
from prefect.client.schemas.actions import LogCreate
from prefect.exceptions import MissingContextError
from prefect.logging.formatters import JsonFormatter
from prefect.logging.highlighters import PrefectConsoleHighlighter
from prefect.settings import (
    PREFECT_API_URL,
    PREFECT_LOGGING_COLORS,
    PREFECT_LOGGING_INTERNAL_LEVEL,
    PREFECT_LOGGING_MARKUP,
    PREFECT_LOGGING_TO_API_BATCH_INTERVAL,
    PREFECT_LOGGING_TO_API_BATCH_SIZE,
    PREFECT_LOGGING_TO_API_MAX_LOG_SIZE,
    PREFECT_LOGGING_TO_API_WHEN_MISSING_FLOW,
)
from prefect.types._datetime import from_timestamp

if sys.version_info >= (3, 12):
    StreamHandler = logging.StreamHandler[TextIO]
else:
    if TYPE_CHECKING:
        StreamHandler = logging.StreamHandler[TextIO]
    else:
        StreamHandler = logging.StreamHandler

if TYPE_CHECKING:
    from prefect.client.schemas.objects import FlowRun, TaskRun


_api_log_sink: Callable[[Dict[str, Any]], None] | None = None


class _SerializedLog(dict[str, Any]):
    """A log payload that keeps its encoding until the dict changes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._serialized_log: bytes | None = None
        self._snapshot = dict(self)

    @classmethod
    def _from_serialized_log(
        cls, log: dict[str, Any], serialized_log: bytes
    ) -> _SerializedLog:
        instance = cls(log)
        instance._serialized_log = serialized_log
        return instance

    def get_serialized_log(self) -> bytes | None:
        """Return the cached encoding when the payload is unchanged."""
        if self._serialized_log is not None and self == self._snapshot:
            return self._serialized_log
        return None


def set_api_log_sink(sink: Callable[[Dict[str, Any]], None] | None) -> None:
    global _api_log_sink
    _api_log_sink = sink


def emit_api_log(log: Dict[str, Any]) -> None:
    if _api_log_sink is not None:
        _api_log_sink(log)
        return

    APILogWorker.instance().send(log)


class APILogWorker(BatchedQueueService[bytes]):
    @property
    def max_batch_size(self) -> int:
        # A batch takes logs until it reaches this size, and the last log it takes
        # can be a maximum size log. Leave room for that log and for the opening
        # bracket of the request body, so the request fits in the configured
        # batch size. A batch always takes at least one log.
        return max(
            PREFECT_LOGGING_TO_API_BATCH_SIZE.value()
            - PREFECT_LOGGING_TO_API_MAX_LOG_SIZE.value()
            - 1,
            1,
        )

    @property
    def min_interval(self) -> float | None:
        return PREFECT_LOGGING_TO_API_BATCH_INTERVAL.value()

    def send(self, item: Dict[str, Any] | bytes) -> None:
        """
        Queue a log to send to the API.

        Accepts a `LogCreate`-compatible dict, such as one returned by
        `APILogHandler.prepare`, or its serialized JSON. Logs are queued as JSON
        so each one is held once and is not serialized again when its batch is
        sent.
        """
        if isinstance(item, _SerializedLog):
            serialized_log = item.get_serialized_log()
            if serialized_log is not None:
                item = serialized_log
            else:
                item = to_json(
                    {
                        key: value
                        for key, value in item.items()
                        if key != "__payload_size__"
                    }
                )
        elif isinstance(item, dict):
            item = to_json(
                {key: value for key, value in item.items() if key != "__payload_size__"}
            )
        super().send(item)

    async def _handle_batch(self, items: list[bytes]):
        try:
            await self._client.request(
                "POST",
                "/logs/",
                content=b"[" + b",".join(items) + b"]",
                headers={"Content-Type": "application/json"},
            )
        except Exception as e:
            # Roughly replicate the behavior of the stdlib logger error handling
            if logging.raiseExceptions and sys.stderr:
                sys.stderr.write("--- Error logging to API ---\n")
                if PREFECT_LOGGING_INTERNAL_LEVEL.value() == "DEBUG":
                    traceback.print_exc(file=sys.stderr)
                else:
                    # Only log the exception message in non-DEBUG mode
                    sys.stderr.write(str(e))

    @asynccontextmanager
    async def _lifespan(self):
        async with get_client() as self._client:
            yield

    @classmethod
    def instance(cls: Type[Self], *args: Any) -> Self:
        settings = (
            PREFECT_LOGGING_TO_API_BATCH_SIZE.value(),
            PREFECT_API_URL.value(),
            PREFECT_LOGGING_TO_API_MAX_LOG_SIZE.value(),
        )

        # Ensure a unique worker is retrieved per relevant logging settings
        return super().instance(*settings, *args)

    def _get_size(self, item: bytes) -> int:
        # Count the comma or closing bracket that follows each log in the request
        # body, so a full batch stays within the configured batch size
        return len(item) + 1


class APILogHandler(logging.Handler):
    """
    A logging handler that sends logs to the Prefect API.

    Sends log records to the `APILogWorker` which manages sending batches of logs in
    the background.
    """

    def flush(self) -> None:
        """
        Tell the `APILogWorker` to send any currently enqueued logs and block until
        completion.

        Use `aflush` from async contexts instead.
        """
        loop = get_running_loop()
        if loop:
            if in_global_loop():  # Guard against internal misuse
                raise RuntimeError(
                    "Cannot call `APILogWorker.flush` from the global event loop; it"
                    " would block the event loop and cause a deadlock. Use"
                    " `APILogWorker.aflush` instead."
                )

            # Not ideal, but this method is called by the stdlib and cannot return a
            # coroutine so we just schedule the drain in a new thread and continue
            from_sync.call_soon_in_new_thread(create_call(APILogWorker.drain_all))
        else:
            # We set a timeout of 5s because we don't want to block forever if the worker
            # is stuck. This can occur when the handler is being shutdown and the
            # `logging._lock` is held but the worker is attempting to emit logs resulting
            # in a deadlock.
            APILogWorker.drain_all(timeout=5)

    @classmethod
    async def aflush(cls) -> None:
        """
        Tell the `APILogWorker` to send any currently enqueued logs and block until
        completion.
        """

        result = APILogWorker.drain_all()
        if inspect.isawaitable(result):
            await result

    def emit(self, record: logging.LogRecord) -> None:
        """
        Send a log to the `APILogWorker`
        """
        try:
            from prefect.context import get_settings_context

            profile = get_settings_context()

            if not profile.settings.logging.to_api.enabled:
                return  # Respect the global settings toggle
            if not getattr(record, "send_to_api", True):
                return  # Do not send records that have opted out

            log = self.prepare(record)
            emit_api_log(log)

        except Exception:
            self.handleError(record)

    def handleError(self, record: logging.LogRecord) -> None:
        _, exc, _ = sys.exc_info()

        if isinstance(exc, MissingContextError):
            log_handling_when_missing_flow = (
                PREFECT_LOGGING_TO_API_WHEN_MISSING_FLOW.value()
            )
            if log_handling_when_missing_flow == "warn":
                # Warn when a logger is used outside of a run context, the stack level here
                # gets us to the user logging call
                warnings.warn(
                    f"{exc} Set PREFECT_LOGGING_TO_API_WHEN_MISSING_FLOW=ignore to suppress this warning.",
                    stacklevel=8,
                )
                return
            elif log_handling_when_missing_flow == "ignore":
                return
            else:
                raise exc

        # Display a longer traceback for other errors
        return super().handleError(record)

    def prepare(self, record: logging.LogRecord) -> dict[str, Any]:
        """
        Convert a `logging.LogRecord` to the API `LogCreate` schema and serialize.

        This infers the linked flow or task run from the log record or the current
        run context.

        If a flow run id cannot be found, the log will be dropped.

        Logs exceeding the maximum size will be dropped.
        """
        flow_run_id = getattr(record, "flow_run_id", None)
        task_run_id = getattr(record, "task_run_id", None)
        worker_id = getattr(record, "worker_id", None)

        if not flow_run_id:
            try:
                from prefect.context import get_run_context

                context = get_run_context()
            except MissingContextError:
                raise MissingContextError(
                    f"Logger {record.name!r} attempted to send logs to the API without"
                    " a flow run id. The API log handler can only send logs within"
                    " flow run contexts unless the flow run id is manually provided."
                ) from None

            if flow_run := getattr(context, "flow_run", None):
                if TYPE_CHECKING:
                    assert isinstance(flow_run, FlowRun)
                flow_run_id = flow_run.id
            elif task_run := getattr(context, "task_run", None):
                if TYPE_CHECKING:
                    assert isinstance(task_run, TaskRun)
                flow_run_id = task_run.flow_run_id
                task_run_id = task_run_id or task_run.id
            else:
                raise ValueError(
                    "Encountered malformed run context. Does not contain flow or task "
                    "run information."
                )

        # Parsing to a `LogCreate` object here gives us nice parsing error messages
        # from the standard lib `handleError` method if something goes wrong and
        # prevents malformed logs from entering the queue
        if isinstance(flow_run_id, str):
            try:
                flow_run_id = uuid.UUID(flow_run_id)
            except ValueError:
                flow_run_id = None

        formatted_message = self.format(record)

        log = LogCreate(
            flow_run_id=flow_run_id,
            task_run_id=task_run_id,
            worker_id=worker_id,
            name=record.name,
            level=record.levelno,
            timestamp=from_timestamp(getattr(record, "created", None) or time.time()),  # pyright: ignore[reportArgumentType]
            message=formatted_message,
        ).model_dump(mode="json")

        serialized_log = self._serialize_log(log)
        log_size = serialized_log["__payload_size__"]
        if log_size > PREFECT_LOGGING_TO_API_MAX_LOG_SIZE.value():
            max_size = PREFECT_LOGGING_TO_API_MAX_LOG_SIZE.value()
            oversize = log_size - max_size
            BUFFER = 50
            truncated_length = max(len(formatted_message) - oversize - BUFFER, 0)
            truncated_message = formatted_message[:truncated_length] + "... [truncated]"

            log = LogCreate(
                flow_run_id=flow_run_id,
                task_run_id=task_run_id,
                worker_id=worker_id,
                name=record.name,
                level=record.levelno,
                timestamp=from_timestamp(
                    getattr(record, "created", None) or time.time()  # pyright: ignore[reportArgumentType] DateTime is split into two types depending on Python version
                ),
                message=truncated_message,
            ).model_dump(mode="json")

            serialized_log = self._serialize_log(log)

        return serialized_log

    def _serialize_log(self, log: dict[str, Any]) -> _SerializedLog:
        """Encode a log once and retain its encoded size for queueing."""
        serialized_log = to_json(log)
        return _SerializedLog._from_serialized_log(
            {**log, "__payload_size__": len(serialized_log)}, serialized_log
        )


class WorkerAPILogHandler(APILogHandler):
    def emit(self, record: logging.LogRecord) -> None:
        # Standalone worker logs (as opposed to run logs) are Cloud-only.
        if (
            not getattr(record, "worker_id", None)
            or determine_server_type() != ServerType.CLOUD
        ):
            return
        super().emit(record)

    def prepare(self, record: logging.LogRecord) -> dict[str, Any]:
        """
        Convert a `logging.LogRecord` to the API `LogCreate` schema and serialize.

        This will add in the worker id to the log.

        Logs exceeding the maximum size will be dropped.
        """

        worker_id = getattr(record, "worker_id", None)

        log = LogCreate(
            worker_id=worker_id,
            name=record.name,
            level=record.levelno,
            timestamp=from_timestamp(getattr(record, "created", None) or time.time()),  # pyright: ignore[reportArgumentType] DateTime is split into two types depending on Python version
            message=self.format(record),
        ).model_dump(mode="json")

        serialized_log = self._serialize_log(log)
        log_size = serialized_log["__payload_size__"]
        if log_size > PREFECT_LOGGING_TO_API_MAX_LOG_SIZE.value():
            raise ValueError(
                f"Log of size {log_size} is greater than the max size of "
                f"{PREFECT_LOGGING_TO_API_MAX_LOG_SIZE.value()}"
            )

        return serialized_log


class _SafeStreamHandler(StreamHandler):
    """A StreamHandler that gracefully handles closed streams during teardown.

    The stdlib StreamHandler.emit() catches ValueError internally and routes
    it to handleError(), which prints a noisy traceback to sys.stderr. We
    suppress that for ValueError so background threads logging after stream
    teardown stay silent.

    Context-managed locking also prevents asynchronous cancellation from
    leaving the handler locked on Python 3.12 and earlier.
    """

    def handle(self, record: logging.LogRecord) -> bool:
        filtered = self.filter(record)
        if isinstance(filtered, logging.LogRecord):
            record = filtered
        if filtered:
            lock = self.lock
            assert lock is not None
            with lock:
                self.emit(record)
        return cast(bool, filtered)

    def flush(self) -> None:
        lock = self.lock
        assert lock is not None
        with lock:
            if self.stream and hasattr(self.stream, "flush"):
                self.stream.flush()

    def handleError(self, record: logging.LogRecord) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, ValueError) and "closed file" in str(exc):
            return
        super().handleError(record)


class PrefectConsoleHandler(StreamHandler):
    def __init__(
        self,
        stream: TextIO | None = None,
        highlighter: type[Highlighter] = PrefectConsoleHighlighter,
        styles: dict[str, str] | None = None,
        level: int | str = logging.NOTSET,
        *,
        rich_tracebacks: bool | str = False,
        tracebacks_word_wrap: bool | str = False,
        tracebacks_extra_lines: int | str = 3,
    ):
        """
        The default console handler for Prefect, which highlights log levels,
        web and file URLs, flow and task (run) names, and state types in the
        local console (terminal).

        Highlighting can be toggled on/off with the PREFECT_LOGGING_COLORS setting.
        For finer control, use logging.yml to add or remove styles, and/or
        adjust colors.

        Set `rich_tracebacks` to render exceptions with Rich instead of the
        formatter's plain-text traceback. Use `tracebacks_word_wrap` and
        `tracebacks_extra_lines` to control source line wrapping and context.
        """
        super().__init__(stream=stream)

        self._rich_tracebacks = (
            TypeAdapter(bool).validate_python(rich_tracebacks)
            if isinstance(rich_tracebacks, str)
            else rich_tracebacks
        )
        self._tracebacks_word_wrap = (
            TypeAdapter(bool).validate_python(tracebacks_word_wrap)
            if isinstance(tracebacks_word_wrap, str)
            else tracebacks_word_wrap
        )
        self._tracebacks_extra_lines = int(tracebacks_extra_lines)

        self._styled_console = PREFECT_LOGGING_COLORS.value()
        markup_console = PREFECT_LOGGING_MARKUP.value()
        if self._styled_console:
            highlighter_instance = highlighter()
            theme = Theme(styles, inherit=False)
        else:
            highlighter_instance = NullHighlighter()
            theme = Theme(inherit=False)

        if isinstance(level, str):
            self.level: int = logging.getLevelNamesMapping()[level]
        else:
            self.level: int = level

        self.console: Console = Console(
            highlighter=highlighter_instance,
            theme=theme,
            file=self.stream,
            markup=markup_console,
        )

    def _render_traceback(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_traceback: TracebackType | None,
    ) -> Traceback:
        return Traceback.from_exception(
            exc_type,
            exc_value,
            exc_traceback,
            word_wrap=self._tracebacks_word_wrap,
            extra_lines=self._tracebacks_extra_lines,
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            exc_info = record.exc_info
            if (
                self._rich_tracebacks
                and exc_info
                and exc_info[0] is not None
                and not isinstance(self.formatter, JsonFormatter)
                and not self.console.options.ascii_only
            ):
                traceback = self._render_traceback(*exc_info)
                message_record = copy(record)
                message_record.exc_info = None
                message_record.exc_text = None
                with self.console:
                    self.console.print(self.format(message_record), soft_wrap=True)
                    with self.console.use_theme(Theme()):
                        if self._styled_console:
                            self.console.print(traceback)
                        else:
                            segments = self.console.render(traceback)
                            self.console.print(Segments(Segment.strip_styles(segments)))
            else:
                self.console.print(self.format(record), soft_wrap=True)
        except RecursionError:
            # This was copied over from logging.StreamHandler().emit()
            # https://bugs.python.org/issue36272
            raise
        except Exception:
            self.handleError(record)
