from __future__ import annotations

import logging
import traceback
from types import TracebackType
from typing import Any, Literal, Optional, Tuple, Type, Union

from prefect._internal.schemas import serializers
from prefect.serializers import JSONSerializer, prefect_json_object_encoder
from prefect.utilities.importtools import to_qualified_name

ExceptionInfoType = Union[
    Tuple[Type[BaseException], BaseException, Optional[TracebackType]],
    Tuple[None, None, None],
]


def _make_record_serializable(record_dict: dict[str, Any]) -> dict[str, Any]:
    """
    Convert a log record dict to be JSON-serializable by replacing
    non-serializable values with placeholder strings.

    This is used as a fallback when the initial serialization attempt fails,
    which can happen when log records contain objects like websocket connections
    or other non-serializable types.
    """
    result = {}
    for key, value in record_dict.items():
        try:
            serializers.to_json_bytes(value)
            result[key] = value
        except (TypeError, ValueError):
            result[key] = f"<non-serializable: {type(value).__name__}>"
    return result


def format_exception_info(exc_info: ExceptionInfoType) -> dict[str, Any]:
    # if sys.exc_info() returned a (None, None, None) tuple,
    # then there's nothing to format
    if exc_info[0] is None:
        return {}

    (exception_type, exception_obj, exception_traceback) = exc_info
    return {
        "type": exception_type.__name__,
        "message": str(exception_obj),
        "traceback": (
            "".join(traceback.format_tb(exception_traceback))
            if exception_traceback
            else None
        ),
    }


def _json_log_object_encoder(obj: Any) -> Any:
    """
    Encode log objects like `prefect_json_object_encoder`, omitting exception
    `args` so unformatted values (e.g. `CalledProcessError` stdout/stderr) are
    not leaked into JSON logs.
    """
    if isinstance(obj, BaseException):
        return {"__exc_type__": to_qualified_name(obj.__class__), "message": str(obj)}
    return prefect_json_object_encoder(obj)


class JsonFormatter(logging.Formatter):
    """
    Formats log records as a JSON string.

    The format may be specified as "pretty" to format the JSON with indents and
    newlines.
    """

    def __init__(
        self, fmt: Literal["pretty", "default"], dmft: str, style: str
    ) -> None:  # noqa
        super().__init__()

        if fmt not in ["pretty", "default"]:
            raise ValueError("Format must be either 'pretty' or 'default'.")

        self.serializer: JSONSerializer = JSONSerializer(
            jsonlib=serializers.__name__,
            object_encoder=to_qualified_name(_json_log_object_encoder),
            object_decoder=None,
            dumps_kwargs={"indent": 2} if fmt == "pretty" else {},
        )

    def format(self, record: logging.LogRecord) -> str:
        record_dict = record.__dict__.copy()

        # GCP severity detection compatibility
        record_dict.setdefault("severity", record.levelname)

        # replace any exception tuples returned by `sys.exc_info()`
        # with a JSON-serializable `dict`.
        if record.exc_info:
            record_dict["exc_info"] = format_exception_info(record.exc_info)

        try:
            log_json_bytes = self.serializer.dumps(record_dict)
        except Exception:
            record_dict = _make_record_serializable(record_dict)
            log_json_bytes = self.serializer.dumps(record_dict)

        return log_json_bytes.decode()


class PrefectFormatter(logging.Formatter):
    def __init__(
        self,
        format: str | None = None,
        datefmt: str | None = None,
        style: Literal["%", "{", "$"] = "%",
        validate: bool = True,
        *,
        defaults: dict[str, Any] | None = None,
        task_run_fmt: str | None = None,
        flow_run_fmt: Optional[str] = None,
    ) -> None:
        """
        Implementation of the standard Python formatter with support for multiple
        message formats.

        """
        # See https://github.com/python/cpython/blob/c8c6113398ee9a7867fe9b08bc539cceb61e2aaa/Lib/logging/__init__.py#L546
        # for implementation details

        init_kwargs: dict[str, Any] = {}
        style_kwargs: dict[str, Any] = {}

        init_kwargs["defaults"] = defaults
        style_kwargs["defaults"] = defaults

        init_kwargs["validate"] = validate

        super().__init__(format, datefmt, style, **init_kwargs)

        self.flow_run_fmt = flow_run_fmt
        self.task_run_fmt = task_run_fmt

        # Retrieve the style class from the base class to avoid importing private
        # `_STYLES` mapping
        style_class = type(self._style)

        self._flow_run_style = (
            style_class(flow_run_fmt, **style_kwargs) if flow_run_fmt else self._style
        )
        self._task_run_style = (
            style_class(task_run_fmt, **style_kwargs) if task_run_fmt else self._style
        )
        if validate:
            self._flow_run_style.validate()
            self._task_run_style.validate()

    def formatMessage(self, record: logging.LogRecord) -> str:
        if record.name == "prefect.flow_runs":
            style = self._flow_run_style
        elif record.name == "prefect.task_runs":
            style = self._task_run_style
        else:
            style = self._style

        return style.format(record)
