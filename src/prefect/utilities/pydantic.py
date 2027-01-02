import dataclasses
from collections import deque
from typing import (
    Any,
    Callable,
    Generic,
    Optional,
    TypeVar,
    Union,
    cast,
    get_origin,
    overload,
)

from pydantic import (
    BaseModel,
    PlainSerializer,
    RootModel,
    Secret,
    TypeAdapter,
    ValidationError,
    WrapSerializer,
)
from pydantic_core import to_jsonable_python
from typing_extensions import Literal

from prefect.utilities.dispatch import get_dispatch_key, lookup_type, register_base_type
from prefect.utilities.importtools import from_qualified_name, to_qualified_name
from prefect.utilities.names import obfuscate

D = TypeVar("D", bound=Any)
M = TypeVar("M", bound=BaseModel)
T = TypeVar("T", bound=Any)


def _reduce_model(self: BaseModel) -> tuple[Any, ...]:
    """
    Helper for serializing a cythonized model with cloudpickle.

    Keyword arguments can provide additional settings to the `json` call. Since
    `__reduce__` takes no arguments, these are set on the `__reduce_kwargs__` attr.
    """
    return (
        _unreduce_model,
        (
            to_qualified_name(type(self)),
            self.model_dump_json(**getattr(self, "__reduce_kwargs__", {})),
        ),
    )


def _unreduce_model(model_name: str, json: str) -> Any:
    """Helper for restoring model after serialization"""
    model = from_qualified_name(model_name)
    return model.model_validate_json(json)


@overload
def add_cloudpickle_reduction(__model_cls: type[M]) -> type[M]: ...


@overload
def add_cloudpickle_reduction(
    __model_cls: None = None, **kwargs: Any
) -> Callable[[type[M]], type[M]]: ...


def add_cloudpickle_reduction(
    __model_cls: Optional[type[M]] = None, **kwargs: Any
) -> Union[type[M], Callable[[type[M]], type[M]]]:
    """
    Adds a `__reducer__` to the given class that ensures it is cloudpickle compatible.

    Workaround for issues with cloudpickle when using cythonized pydantic which
    throws exceptions when attempting to pickle the class which has "compiled"
    validator methods dynamically attached to it.

    We cannot define this utility in the model class itself because the class is the
    type that contains unserializable methods.

    Any model using some features of Pydantic (e.g. `Path` validation) with a Cython
    compiled Pydantic installation may encounter pickling issues.

    See related issue at https://github.com/cloudpipe/cloudpickle/issues/408
    """
    if __model_cls:
        __model_cls.__reduce__ = _reduce_model
        setattr(__model_cls, "__reduce_kwargs__", kwargs)
        return __model_cls

    def reducer_with_kwargs(__model_cls: type[M]) -> type[M]:
        return add_cloudpickle_reduction(__model_cls, **kwargs)

    return reducer_with_kwargs


def get_class_fields_only(model: type[BaseModel]) -> set[str]:
    """
    Gets all the field names defined on the model class but not any parent classes.
    Any fields that are on the parent but redefined on the subclass are included.
    """
    subclass_class_fields = set(model.__annotations__.keys())
    parent_class_fields: set[str] = set()

    for base in model.__class__.__bases__:
        if issubclass(base, BaseModel):
            parent_class_fields.update(base.__annotations__.keys())

    return (subclass_class_fields - parent_class_fields) | (
        subclass_class_fields & parent_class_fields
    )


def add_type_dispatch(model_cls: type[M]) -> type[M]:
    """
    Extend a Pydantic model to add a 'type' field that is used as a discriminator field
    to dynamically determine the subtype that when deserializing models.

    This allows automatic resolution to subtypes of the decorated model.

    If a type field already exists, it should be a string literal field that has a
    constant value for each subclass. The default value of this field will be used as
    the dispatch key.

    If a type field does not exist, one will be added. In this case, the value of the
    field will be set to the value of the `__dispatch_key__`. The base class should
    define a `__dispatch_key__` class method that is used to determine the unique key
    for each subclass. Alternatively, each subclass can define the `__dispatch_key__`
    as a string literal.

    The base class must not define a 'type' field. If it is not desirable to add a field
    to the model and the dispatch key can be tracked separately, the lower level
    utilities in `prefect.utilities.dispatch` should be used directly.
    """
    defines_dispatch_key = hasattr(
        model_cls, "__dispatch_key__"
    ) or "__dispatch_key__" in getattr(model_cls, "__annotations__", {})

    defines_type_field = "type" in model_cls.model_fields

    if not defines_dispatch_key and not defines_type_field:
        raise ValueError(
            f"Model class {model_cls.__name__!r} does not define a `__dispatch_key__` "
            "or a type field. One of these is required for dispatch."
        )

    elif not defines_dispatch_key and defines_type_field:
        field_type_annotation = model_cls.model_fields["type"].annotation
        if field_type_annotation is not str and field_type_annotation is not None:
            raise TypeError(
                f"Model class {model_cls.__name__!r} defines a 'type' field with "
                f"type {getattr(field_type_annotation, '__name__', field_type_annotation)!r} "
                "but it must be 'str'."
            )

        # Set the dispatch key to retrieve the value from the type field
        @classmethod
        def dispatch_key_from_type_field(cls: type[M]) -> str:
            return cls.model_fields["type"].default

        setattr(model_cls, "__dispatch_key__", dispatch_key_from_type_field)

    else:
        raise ValueError(
            f"Model class {model_cls.__name__!r} defines a `__dispatch_key__` "
            "and a type field. Only one of these may be defined for dispatch."
        )

    cls_init = model_cls.__init__
    cls_new = model_cls.__new__

    def __init__(__pydantic_self__: M, **data: Any) -> None:
        type_string = (
            get_dispatch_key(__pydantic_self__)
            if type(__pydantic_self__) is not model_cls
            else "__base__"
        )
        data.setdefault("type", type_string)
        cls_init(__pydantic_self__, **data)

    def __new__(cls: type[M], **kwargs: Any) -> M:
        if "type" in kwargs:
            try:
                subcls = lookup_type(cls, dispatch_key=kwargs["type"])
            except KeyError as exc:
                raise ValidationError.from_exception_data(
                    title=cls.__name__,
                    line_errors=[{"type": str(exc), "input": kwargs["type"]}],
                    input_type="python",
                )
            return cls_new(subcls)
        else:
            return cls_new(cls)

    model_cls.__init__ = __init__
    model_cls.__new__ = __new__

    register_base_type(model_cls)

    return model_cls


class PartialModel(Generic[M]):
    """
    A utility for creating a Pydantic model in several steps.

    Fields may be set at initialization, via attribute assignment, or at finalization
    when the concrete model is returned.

    Pydantic validation does not occur until finalization.

    Each field can only be set once and a `ValueError` will be raised on assignment if
    a field already has a value.

    Example:
        ```python
        class MyModel(BaseModel):
            x: int
            y: str
            z: float

        partial_model = PartialModel(MyModel, x=1)
        partial_model.y = "two"
        model = partial_model.finalize(z=3.0)
        ```
    """

    def __init__(self, __model_cls: type[M], **kwargs: Any) -> None:
        self.fields = kwargs
        # Set fields first to avoid issues if `fields` is also set on the `model_cls`
        # in our custom `setattr` implementation.
        self.model_cls = __model_cls

        for name in kwargs.keys():
            self.raise_if_not_in_model(name)

    def finalize(self, **kwargs: Any) -> M:
        for name in kwargs.keys():
            self.raise_if_already_set(name)
            self.raise_if_not_in_model(name)
        return self.model_cls(**self.fields, **kwargs)

    def raise_if_already_set(self, name: str) -> None:
        if name in self.fields:
            raise ValueError(f"Field {name!r} has already been set.")

    def raise_if_not_in_model(self, name: str) -> None:
        if name not in self.model_cls.model_fields:
            raise ValueError(f"Field {name!r} is not present in the model.")

    def __setattr__(self, __name: str, __value: Any) -> None:
        if __name in {"fields", "model_cls"}:
            return super().__setattr__(__name, __value)

        self.raise_if_already_set(__name)
        self.raise_if_not_in_model(__name)
        self.fields[__name] = __value

    def __repr__(self) -> str:
        dsp_fields = ", ".join(
            f"{key}={repr(value)}" for key, value in self.fields.items()
        )
        return f"PartialModel(cls={self.model_cls.__name__}, {dsp_fields})"


def custom_pydantic_encoder(
    type_encoders: dict[Any, Callable[[type[Any]], Any]], obj: Any
) -> Any:
    # Check the class type and its superclasses for a matching encoder
    for base in obj.__class__.__mro__[:-1]:
        try:
            encoder = type_encoders[base]
        except KeyError:
            continue

        return encoder(obj)
    else:  # We have exited the for loop without finding a suitable encoder
        if isinstance(obj, BaseModel):
            return obj.model_dump(mode="json")
        else:
            return to_jsonable_python(obj)


def parse_obj_as(
    type_: type[T],
    data: Any,
    mode: Literal["python", "json", "strings"] = "python",
) -> T:
    """Parse a given data structure as a Pydantic model via `TypeAdapter`.

    Read more about `TypeAdapter` [here](https://docs.pydantic.dev/latest/concepts/type_adapter/).

    Args:
        type_: The type to parse the data as.
        data: The data to be parsed.
        mode: The mode to use for parsing, either `python`, `json`, or `strings`.
            Defaults to `python`, where `data` should be a Python object (e.g. `dict`).

    Returns:
        The parsed `data` as the given `type_`.


    Example:
        Basic Usage of `parse_as`
        ```python
        from prefect.utilities.pydantic import parse_as
        from pydantic import BaseModel

        class ExampleModel(BaseModel):
            name: str

        # parsing python objects
        parsed = parse_as(ExampleModel, {"name": "Marvin"})
        assert isinstance(parsed, ExampleModel)
        assert parsed.name == "Marvin"

        # parsing json strings
        parsed = parse_as(
            list[ExampleModel],
            '[{"name": "Marvin"}, {"name": "Arthur"}]',
            mode="json"
        )
        assert all(isinstance(item, ExampleModel) for item in parsed)
        assert parsed[0].name == "Marvin"
        assert parsed[1].name == "Arthur"

        # parsing raw strings
        parsed = parse_as(int, '123', mode="strings")
        assert isinstance(parsed, int)
        assert parsed == 123
        ```

    """
    adapter = TypeAdapter(type_)

    origin: Optional[Any] = get_origin(type_)
    if origin is list and isinstance(data, dict):
        values_dict: dict[Any, Any] = data
        if values_dict:
            data = next(iter(values_dict.values()))

    parser: Callable[[Any], T] = getattr(adapter, f"validate_{mode}")

    return parser(data)


def _field_has_custom_serializer(model_cls: type[Any], field_name: str) -> bool:
    decorators = getattr(model_cls, "__pydantic_decorators__", None)
    if decorators is not None:
        if any(
            name not in ("ser_model", "_ser_model")
            for name in decorators.model_serializers
        ):
            return True
        for dec in decorators.field_serializers.values():
            if "*" in dec.info.fields or field_name in dec.info.fields:
                return True
    fields = getattr(model_cls, "model_fields", None) or getattr(
        model_cls, "__pydantic_fields__", None
    )
    field_info = fields.get(field_name) if isinstance(fields, dict) else None
    if field_info and any(
        isinstance(meta, (PlainSerializer, WrapSerializer))
        for meta in field_info.metadata
    ):
        return True
    return False


_SER_JSON_CONFIG_KEYS = (
    "ser_json_bytes",
    "ser_json_timedelta",
    "ser_json_inf_nan",
)


def _extract_ser_json_config(
    model_config: Any, parent_config: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    merged = dict(parent_config) if parent_config else {}
    if isinstance(model_config, dict):
        for key in _SER_JSON_CONFIG_KEYS:
            if key in model_config:
                merged[key] = model_config[key]
    return merged or None


def _merge_specs(all_spec: Any, key_spec: Any) -> Any:
    if all_spec is None:
        return key_spec
    if key_spec is None:
        return all_spec
    if key_spec is True or key_spec is Ellipsis:
        return True
    if all_spec is True or all_spec is Ellipsis:
        return key_spec
    if not isinstance(all_spec, (set, dict)):
        return key_spec
    if not isinstance(key_spec, (set, dict)):
        return all_spec
    if isinstance(all_spec, set) and isinstance(key_spec, set):
        return all_spec | key_spec
    dict_a = (
        {k: True for k in all_spec} if isinstance(all_spec, set) else dict(all_spec)
    )
    dict_b = (
        {k: True for k in key_spec} if isinstance(key_spec, set) else dict(key_spec)
    )
    merged: dict[Any, Any] = dict(dict_a)
    for k, v in dict_b.items():
        merged[k] = _merge_specs(merged[k], v) if k in merged else v
    return merged


def _sub_spec(spec: Any, key: Any) -> Any:
    if isinstance(spec, dict):
        has_key = key in spec
        has_all = "__all__" in spec
        if has_key and has_all:
            merged = _merge_specs(spec["__all__"], spec[key])
            return merged if isinstance(merged, (set, dict)) else None
        if has_key:
            sub = spec[key]
            return sub if isinstance(sub, (set, dict)) else None
        if has_all:
            sub = spec["__all__"]
            return sub if isinstance(sub, (set, dict)) else None
    return None


def _normalize_sequence_spec(spec: Any, length: int) -> Any:
    if isinstance(spec, set):
        return {
            k + length
            if isinstance(k, int) and not isinstance(k, bool) and k < 0
            else k
            for k in spec
        }
    if isinstance(spec, dict):
        return {
            (
                k + length
                if isinstance(k, int) and not isinstance(k, bool) and k < 0
                else k
            ): v
            for k, v in spec.items()
        }
    return spec


def _filter_sequence_items(
    raw_items: list[Any], include: Any, exclude: Any
) -> list[tuple[Any, Any, Any]]:
    length = len(raw_items)
    include = _normalize_sequence_spec(include, length)
    exclude = _normalize_sequence_spec(exclude, length)
    filtered: list[tuple[Any, Any, Any]] = []
    for idx, item in enumerate(raw_items):
        if isinstance(include, set):
            if idx not in include and "__all__" not in include:
                continue
        elif isinstance(include, dict):
            if idx in include:
                if include[idx] is False:
                    continue
            elif "__all__" in include:
                if include["__all__"] is False:
                    continue
            else:
                continue

        if isinstance(exclude, set):
            if idx in exclude or "__all__" in exclude:
                continue
        elif isinstance(exclude, dict):
            exc_val = exclude[idx] if idx in exclude else exclude.get("__all__")
            if exc_val is True or exc_val is Ellipsis:
                continue

        filtered.append((item, _sub_spec(include, idx), _sub_spec(exclude, idx)))
    return filtered


def _json_dict_key(key: Any, ser_config: dict[str, Any] | None) -> Any:
    json_map = (
        TypeAdapter(object, config=cast(Any, ser_config)).dump_python(
            {key: None}, mode="json"
        )
        if ser_config
        else to_jsonable_python({key: None})
    )
    return next(iter(json_map.keys()))


def _dump_json_candidate(
    item: Any,
    context: dict[str, Any],
    *,
    include: Any = None,
    exclude: Any = None,
    ser_config: dict[str, Any] | None = None,
) -> Any:
    by_alias = context.get("by_alias")
    kwargs: dict[str, Any] = {
        "mode": "json",
        "by_alias": by_alias,
        "include": include,
        "exclude": exclude,
        "exclude_unset": bool(context.get("exclude_unset", False)),
        "exclude_defaults": bool(context.get("exclude_defaults", False)),
        "exclude_none": bool(context.get("exclude_none", False)),
        "round_trip": bool(context.get("round_trip", False)),
        "serialize_as_any": bool(context.get("serialize_as_any", False)),
        "context": context,
    }
    if isinstance(item, BaseModel):
        return item.model_dump(**kwargs)
    try:
        adapter = (
            TypeAdapter(type(item), config=cast(Any, ser_config))
            if ser_config
            else TypeAdapter(type(item))
        )
        return adapter.dump_python(item, **kwargs)
    except Exception:
        fallback = (
            TypeAdapter(object, config=cast(Any, ser_config))
            if ser_config
            else TypeAdapter(object)
        )
        return fallback.dump_python(item, **kwargs)


def _overlay_secrets_onto_json(
    raw_value: object,
    json_value: object,
    context: dict[str, Any],
    *,
    preserve_secrets: bool = False,
    allow_positional_match: bool = True,
    include: Any = None,
    exclude: Any = None,
    ser_config: dict[str, Any] | None = None,
) -> object:
    """
    Overlay unwrapped (or obfuscated) secret values onto a JSON-mode serialization
    result, preserving Pydantic's JSON output for all non-secret values (custom
    serializers, excluded fields, aliases, and JSON-stringified dict keys).

    When `preserve_secrets=True`, secret objects are kept as-is instead of being
    unwrapped or obfuscated so downstream serializers (such as
    `BlockDocument.serialize_data`) can handle them.
    """
    if hasattr(raw_value, "get_secret_value"):
        if preserve_secrets:
            return raw_value
        include_secrets = bool(context.get("include_secrets", False))
        secret_value = (
            cast(Secret[object], raw_value).get_secret_value()
            if include_secrets
            else obfuscate(raw_value)
        )
        json_secret = _dump_json_candidate(
            secret_value,
            context,
            include=include,
            exclude=exclude,
            ser_config=ser_config,
        )
        if include_secrets:
            return _overlay_secrets_onto_json(
                secret_value,
                json_secret,
                context,
                preserve_secrets=preserve_secrets,
                allow_positional_match=allow_positional_match,
                include=include,
                exclude=exclude,
                ser_config=ser_config,
            )
        return json_secret
    if isinstance(raw_value, RootModel):
        child_ser_config = _extract_ser_json_config(raw_value.model_config, ser_config)
        return _overlay_secrets_onto_json(
            raw_value.root,
            json_value,
            context,
            preserve_secrets=preserve_secrets,
            allow_positional_match=(
                allow_positional_match
                and not _field_has_custom_serializer(type(raw_value), "root")
            ),
            include=include,
            exclude=exclude,
            ser_config=child_ser_config,
        )
    if isinstance(raw_value, BaseModel) and isinstance(json_value, dict):
        result: dict[Any, Any] = dict(json_value)
        child_ser_config = _extract_ser_json_config(raw_value.model_config, ser_config)
        by_alias = context.get("by_alias")
        if by_alias is None:
            use_alias = bool(raw_value.model_config.get("serialize_by_alias"))
        else:
            use_alias = bool(by_alias)
        for field_name, field_info in type(raw_value).model_fields.items():
            alias = field_info.serialization_alias or field_info.alias
            key = alias if (use_alias and alias) else field_name
            if key not in result:
                continue
            field_allow_positional = (
                allow_positional_match
                and not _field_has_custom_serializer(type(raw_value), field_name)
            )
            result[key] = _overlay_secrets_onto_json(
                getattr(raw_value, field_name),
                result[key],
                context,
                preserve_secrets=preserve_secrets,
                allow_positional_match=field_allow_positional,
                include=_sub_spec(include, field_name),
                exclude=_sub_spec(exclude, field_name),
                ser_config=child_ser_config,
            )
        if raw_value.model_extra:
            for extra_key, extra_val in raw_value.model_extra.items():
                if extra_key in result:
                    result[extra_key] = _overlay_secrets_onto_json(
                        extra_val,
                        result[extra_key],
                        context,
                        preserve_secrets=preserve_secrets,
                        allow_positional_match=allow_positional_match,
                        include=_sub_spec(include, extra_key),
                        exclude=_sub_spec(exclude, extra_key),
                        ser_config=child_ser_config,
                    )
        return result
    if (
        dataclasses.is_dataclass(raw_value)
        and not isinstance(raw_value, type)
        and isinstance(json_value, dict)
    ):
        result = dict(json_value)
        dc_config = getattr(type(raw_value), "__pydantic_config__", None)
        child_ser_config = _extract_ser_json_config(dc_config, ser_config)
        dc_pydantic_fields = getattr(type(raw_value), "__pydantic_fields__", None)
        by_alias = context.get("by_alias")
        if by_alias is None:
            use_alias = bool(
                isinstance(dc_config, dict) and dc_config.get("serialize_by_alias")
            )
        else:
            use_alias = bool(by_alias)
        for dc_field in dataclasses.fields(raw_value):
            field_info = (
                dc_pydantic_fields.get(dc_field.name)
                if isinstance(dc_pydantic_fields, dict)
                else None
            )
            alias = (
                (field_info.serialization_alias or field_info.alias)
                if field_info is not None
                else None
            )
            key = alias if (use_alias and alias) else dc_field.name
            if key in result:
                field_allow_positional = (
                    allow_positional_match
                    and not _field_has_custom_serializer(type(raw_value), dc_field.name)
                )
                result[key] = _overlay_secrets_onto_json(
                    getattr(raw_value, dc_field.name),
                    result[key],
                    context,
                    preserve_secrets=preserve_secrets,
                    allow_positional_match=field_allow_positional,
                    include=_sub_spec(include, dc_field.name),
                    exclude=_sub_spec(exclude, dc_field.name),
                    ser_config=child_ser_config,
                )
        return result
    if isinstance(raw_value, (list, tuple, deque, set, frozenset)) and isinstance(
        json_value, list
    ):
        raw_items = list(raw_value)
        if isinstance(raw_value, (list, tuple, deque)) and (
            include is not None or exclude is not None
        ):
            filtered_items = _filter_sequence_items(raw_items, include, exclude)
        else:
            filtered_items = [(item, None, None) for item in raw_items]
        if allow_positional_match and len(filtered_items) == len(json_value):
            return [
                _overlay_secrets_onto_json(
                    item,
                    j,
                    context,
                    preserve_secrets=preserve_secrets,
                    include=item_inc,
                    exclude=item_exc,
                    ser_config=ser_config,
                )
                for (item, item_inc, item_exc), j in zip(filtered_items, json_value)
            ]
        raw_json_items = [
            _dump_json_candidate(
                item,
                context,
                include=item_inc,
                exclude=item_exc,
                ser_config=ser_config,
            )
            for item, item_inc, item_exc in filtered_items
        ]
        same_length = len(filtered_items) == len(json_value)
        used_indices: set[int] = set()
        overlaid: list[Any] = []
        for pos, j in enumerate(json_value):
            matching_indices = [
                idx
                for idx, raw_j in enumerate(raw_json_items)
                if idx not in used_indices and raw_j == j
            ]
            chosen: int | None = None
            if len(matching_indices) == 1 or (
                len(matching_indices) > 1
                and all(
                    filtered_items[idx][0] == filtered_items[matching_indices[0]][0]
                    for idx in matching_indices[1:]
                )
            ):
                chosen = matching_indices[0]
            elif same_length and pos in matching_indices:
                chosen = pos
            if chosen is not None:
                used_indices.add(chosen)
                item, item_inc, item_exc = filtered_items[chosen]
                overlaid.append(
                    _overlay_secrets_onto_json(
                        item,
                        j,
                        context,
                        preserve_secrets=preserve_secrets,
                        include=item_inc,
                        exclude=item_exc,
                        ser_config=ser_config,
                    )
                )
            else:
                overlaid.append(j)
        return overlaid
    if isinstance(raw_value, dict) and isinstance(json_value, dict):
        raw_dict = cast(dict[Any, Any], raw_value)
        include_secrets = bool(context.get("include_secrets", False))
        if (
            include_secrets
            and not preserve_secrets
            and any(hasattr(k, "get_secret_value") for k in raw_dict)
        ):
            rebuilt: dict[Any, Any] = {}
            for k, v in raw_dict.items():
                if isinstance(include, set):
                    if k not in include and "__all__" not in include:
                        continue
                elif isinstance(include, dict):
                    inc_val = include[k] if k in include else include.get("__all__")
                    if (k not in include and "__all__" not in include) or (
                        inc_val is False
                    ):
                        continue
                if isinstance(exclude, set):
                    if k in exclude or "__all__" in exclude:
                        continue
                elif isinstance(exclude, dict):
                    exc_val = exclude[k] if k in exclude else exclude.get("__all__")
                    if exc_val is True or exc_val is Ellipsis:
                        continue

                val_inc = _sub_spec(include, k)
                val_exc = _sub_spec(exclude, k)
                if hasattr(k, "get_secret_value"):
                    try:
                        masked_key = _json_dict_key(k, ser_config)
                    except Exception:
                        masked_key = None
                    if masked_key is None or masked_key not in json_value:
                        continue
                    unwrapped_k = cast(Secret[object], k).get_secret_value()
                    target_key = _json_dict_key(unwrapped_k, ser_config)
                    json_v = _dump_json_candidate(
                        v,
                        context,
                        include=val_inc,
                        exclude=val_exc,
                        ser_config=ser_config,
                    )
                    if not allow_positional_match and json_v != json_value[masked_key]:
                        continue
                else:
                    if k in json_value:
                        target_key = k
                    elif not isinstance(k, str):
                        try:
                            target_key = _json_dict_key(k, ser_config)
                        except Exception:
                            continue
                        if target_key not in json_value:
                            continue
                    else:
                        continue
                    json_v = json_value[target_key]
                rebuilt[target_key] = _overlay_secrets_onto_json(
                    v,
                    json_v,
                    context,
                    preserve_secrets=preserve_secrets,
                    allow_positional_match=allow_positional_match,
                    include=val_inc,
                    exclude=val_exc,
                    ser_config=ser_config,
                )
            return rebuilt

        result = dict(json_value)
        for k, v in raw_dict.items():
            if k in result:
                target_key = k
            elif not isinstance(k, str):
                try:
                    target_key = _json_dict_key(k, ser_config)
                except Exception:
                    continue
                if target_key not in result:
                    continue
            else:
                continue
            result[target_key] = _overlay_secrets_onto_json(
                v,
                result[target_key],
                context,
                preserve_secrets=preserve_secrets,
                allow_positional_match=allow_positional_match,
                include=_sub_spec(include, k),
                exclude=_sub_spec(exclude, k),
                ser_config=ser_config,
            )
        return result
    return json_value


def handle_secret_render(value: object, context: dict[str, Any]) -> object:
    if hasattr(value, "get_secret_value"):
        include_secrets = bool(context.get("include_secrets", False))
        secret_value = (
            cast(Secret[object], value).get_secret_value()
            if include_secrets
            else obfuscate(value)
        )
        if context.get("serialization_mode") == "json":
            json_secret = _dump_json_candidate(secret_value, context)
            if include_secrets:
                return _overlay_secrets_onto_json(secret_value, json_secret, context)
            return json_secret
        return secret_value
    elif isinstance(value, BaseModel):
        # Pass the serialization mode if available in context
        mode = context.get("serialization_mode", "python")
        by_alias = context.get("by_alias")
        if mode == "json":
            # Overlay secret values onto Pydantic's JSON output so custom serializers,
            # Field(exclude=True), aliases, and non-string dict keys are preserved.
            json_data = value.model_dump(
                mode="json", by_alias=by_alias, context=context
            )
            return _overlay_secrets_onto_json(value, json_data, context)
        else:
            return value.model_dump(by_alias=by_alias, context=context)
    return value
