from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from datetime import datetime, time
from typing import TYPE_CHECKING, Any, cast

import jsonschema
import referencing.exceptions
from jsonschema.exceptions import FormatError
from jsonschema.exceptions import ValidationError as JSONSchemaValidationError
from jsonschema.validators import Draft202012Validator, create
from referencing.jsonschema import ObjectSchema, Schema

from prefect._internal.schemas._registry import non_fetching_registry
from prefect.utilities.collections import remove_nested_keys
from prefect.utilities.schema_tools.hydration import HydrationError, Placeholder

if TYPE_CHECKING:
    from jsonschema.validators import _Validator  # type: ignore


class CircularSchemaRefError(Exception):
    pass


class ValidationError(Exception):
    pass


PLACEHOLDERS_VALIDATOR_NAME = "_placeholders"


def _build_validator() -> type["_Validator"]:
    def _applicable_validators(schema: Schema) -> Iterable[tuple[str, Any]]:
        # the default implementation returns `schema.items()`
        assert not isinstance(schema, bool)
        schema = {**schema, PLACEHOLDERS_VALIDATOR_NAME: None}
        return schema.items()

    def _placeholders(
        _validator: "_Validator", _property: object, instance: Any, _schema: Schema
    ) -> Iterator[JSONSchemaValidationError]:
        if isinstance(instance, HydrationError):
            yield JSONSchemaValidationError(instance.message)

    validators = dict(Draft202012Validator.VALIDATORS)
    validators.update({PLACEHOLDERS_VALIDATOR_NAME: _placeholders})

    format_checker = deepcopy(Draft202012Validator.FORMAT_CHECKER)

    @format_checker.checks("date-time")
    def _is_datetime(instance: object) -> bool:
        if not isinstance(instance, str):
            return True
        try:
            Draft202012Validator.FORMAT_CHECKER.check(instance, "date-time")
            return True
        except FormatError:
            pass
        # Pydantic/SDK serialize naive datetimes without a timezone offset,
        # which RFC 3339 rejects. Require a date/time separator so bare dates
        # are not accepted as date-times.
        if "T" not in instance and "t" not in instance and " " not in instance:
            return False
        try:
            datetime.fromisoformat(instance)
            return True
        except ValueError:
            return False

    @format_checker.checks("time")
    def _is_time(instance: object) -> bool:
        if not isinstance(instance, str):
            return True
        try:
            Draft202012Validator.FORMAT_CHECKER.check(instance, "time")
            return True
        except FormatError:
            pass
        try:
            time.fromisoformat(instance)
            return True
        except ValueError:
            return False

    # It is necessary to `create` a new validator instead of using `extend` because
    # the `extend` method does not accept an `application_validators` parameter.
    # We want `_placeholders` to be applicable always, without needing to modify
    # the schema itself.
    return create(
        meta_schema=Draft202012Validator.META_SCHEMA,
        validators=validators,
        version="prefect",
        type_checker=Draft202012Validator.TYPE_CHECKER,
        format_checker=format_checker,
        id_of=cast(  # the stub for create() is wrong here; id_of accepts (Schema) -> str | None
            Callable[[Schema], str], Draft202012Validator.ID_OF
        ),
        applicable_validators=_applicable_validators,
    )


_VALIDATOR = _build_validator()


def is_valid_schema(schema: ObjectSchema, preprocess: bool = True) -> None:
    if preprocess:
        schema = preprocess_schema(schema)
    try:
        _VALIDATOR.check_schema(schema, format_checker=_VALIDATOR.FORMAT_CHECKER)
    except jsonschema.SchemaError as exc:
        raise ValueError(f"Invalid schema: {exc.message}") from exc


def validate(
    obj: dict[str, Any],
    schema: ObjectSchema,
    raise_on_error: bool = False,
    preprocess: bool = True,
    ignore_required: bool = False,
    allow_none_with_default: bool = False,
) -> list[JSONSchemaValidationError]:
    if preprocess:
        schema = _preprocess_schema(
            schema, allow_none_with_default, ignore_required=ignore_required
        )
    elif ignore_required:
        schema = remove_nested_keys(["required"], schema)

    if raise_on_error:
        try:
            jsonschema.validate(
                obj,
                schema,
                _VALIDATOR,
                format_checker=_VALIDATOR.FORMAT_CHECKER,
                registry=non_fetching_registry(),
            )
        except RecursionError:
            raise CircularSchemaRefError
        except referencing.exceptions.Unresolvable as exc:
            raise ValidationError(f"Validation failed. Failure reason: {exc}") from exc
        except JSONSchemaValidationError as exc:
            if exc.json_path == "$":
                error_message = "Validation failed."
            else:
                error_message = (
                    f"Validation failed for field {exc.json_path.replace('$.', '')!r}."
                )
            error_message += f" Failure reason: {exc.message}"
            raise ValidationError(error_message) from exc
        return []
    else:
        try:
            validator = _VALIDATOR(
                schema,
                format_checker=_VALIDATOR.FORMAT_CHECKER,
                registry=non_fetching_registry(),
            )
            errors = list(validator.iter_errors(obj))  # type: ignore
        except RecursionError:
            raise CircularSchemaRefError
        except referencing.exceptions.Unresolvable as exc:
            raise ValidationError(f"Validation failed. Failure reason: {exc}") from exc
        return errors


def is_valid(obj: dict[str, Any], schema: ObjectSchema) -> bool:
    errors = validate(obj, schema)
    return not errors


def prioritize_placeholder_errors(
    errors: list[JSONSchemaValidationError],
) -> list[JSONSchemaValidationError]:
    errors_by_path: dict[str, list[JSONSchemaValidationError]] = defaultdict(list)
    for error in errors:
        path_str = "->".join(str(p) for p in error.relative_path)
        errors_by_path[path_str].append(error)

    filtered_errors: list[JSONSchemaValidationError] = []
    for grouped_errors in errors_by_path.values():
        placeholders_errors = [
            error
            for error in grouped_errors
            if error.validator == PLACEHOLDERS_VALIDATOR_NAME  # type: ignore  # typing stubs are incomplete
        ]

        if placeholders_errors:
            filtered_errors.extend(placeholders_errors)
        else:
            filtered_errors.extend(grouped_errors)

    return filtered_errors


def build_error_obj(errors: list[JSONSchemaValidationError]) -> dict[str, Any]:
    error_response: dict[str, Any] = {"errors": []}

    # If multiple errors are present for the same path and one of them
    # is a placeholder error, we want only want to use the placeholder error.
    errors = prioritize_placeholder_errors(errors)

    for error in errors:
        # If the Placeholder is not representing an error, we can skip it
        if isinstance(error.instance, Placeholder) and not error.instance.is_error:
            continue

        path = deque(error.relative_path)

        # Required errors should be moved one level down to the property
        # they're associated with, so we add an extra level to the path.
        if error.validator == "required":  # type: ignore
            required_field = error.message.partition(" ")[0].strip("'")
            path.append(required_field)

        current: list[Any] = error_response["errors"]

        # error at the root, just append the error message
        if not path:
            current.append(error.message)

        while path:
            part = path.popleft()
            if isinstance(part, int):
                if not path:
                    current.append({"index": part, "errors": [error.message]})
                else:
                    for entry in current:
                        if isinstance(entry, dict) and entry.get("index") == part:
                            current = cast(list[Any], entry["errors"])
                            break
                    else:
                        new_entry: dict[str, Any] = {"index": part, "errors": []}
                        current.append(new_entry)
                        current = new_entry["errors"]
            else:
                if not path:
                    current.append({"property": part, "errors": [error.message]})
                else:
                    for entry in current:
                        if isinstance(entry, dict) and entry.get("property") == part:
                            current = entry.get("errors", [])
                            break
                    else:
                        new_entry = {"property": part, "errors": []}
                        current.append(new_entry)
                        current = new_entry["errors"]

    valid = not bool(error_response["errors"])
    error_response["valid"] = valid

    return error_response


def _fix_null_typing(
    key: str,
    schema: dict[str, Any],
    required_fields: list[str],
    allow_none_with_default: bool = False,
) -> None:
    """
    Pydantic V1 does not generate a valid Draft2020-12 schema for null types.
    """
    if (
        key not in required_fields
        and "type" in schema
        and schema.get("type") != "null"
        and ("default" not in schema or allow_none_with_default)
    ):
        schema["anyOf"] = [{"type": schema["type"]}, {"type": "null"}]
        del schema["type"]


def _fix_tuple_items(schema: dict[str, Any]) -> None:
    """
    Pydantic V1 does not generate a valid Draft2020-12 schema for tuples.
    """
    if (
        schema.get("items")
        and isinstance(schema["items"], list)
        and not schema.get("prefixItems")
    ):
        schema["prefixItems"] = deepcopy(cast(list[Any], schema["items"]))
        del schema["items"]


def process_properties(
    properties: dict[str, dict[str, Any] | bool],
    required_fields: list[str],
    allow_none_with_default: bool = False,
) -> None:
    for key, schema in properties.items():
        if isinstance(schema, bool):
            continue
        _fix_null_typing(key, schema, required_fields, allow_none_with_default)
        _fix_tuple_items(schema)

        if "properties" in schema:
            process_properties(
                schema["properties"],
                schema.get("required", []),
                allow_none_with_default,
            )


def preprocess_schema(
    schema: ObjectSchema,
    allow_none_with_default: bool = False,
) -> ObjectSchema:
    return _preprocess_schema(schema, allow_none_with_default)


def _preprocess_schema(
    schema: ObjectSchema,
    allow_none_with_default: bool = False,
    *,
    ignore_required: bool = False,
) -> ObjectSchema:
    """Apply compatibility fixes and requirement removal before adding block references."""
    schema = deepcopy(schema)

    if "properties" in schema:
        required_fields = schema.get("required", [])
        process_properties(
            schema["properties"], required_fields, allow_none_with_default
        )

    # Pydantic v1 places reused models under `definitions`, Pydantic v2 under `$defs`
    for definitions_key in ("definitions", "$defs"):
        if definitions_key not in schema:
            continue
        definitions = cast(dict[str, Any], schema[definitions_key])
        for definition in definitions.values():
            if not isinstance(definition, dict):
                continue
            if "properties" in definition:
                required_fields = definition.get("required", [])
                process_properties(
                    definition["properties"], required_fields, allow_none_with_default
                )

    if ignore_required:
        # Preserve synthetic reference requirements by adding them after removal.
        schema = remove_nested_keys(["required"], schema)

    for definitions_key in ("definitions", "$defs"):
        definitions = cast(dict[str, Any], schema.get(definitions_key, {}))
        for name, definition in definitions.items():
            if not isinstance(definition, dict):
                continue
            # Allow block types to be referenced by their id. The block value
            # branch excludes `$ref` so that malformed references are rejected
            # for block schemas without required fields.
            if "block_type_slug" in definition:
                definitions[name] = {
                    "anyOf": [
                        {"allOf": [definition, {"not": {"required": ["$ref"]}}]},
                        {
                            "type": "object",
                            "properties": {
                                "$ref": {
                                    "oneOf": [
                                        {
                                            "type": "string",
                                            "format": "uuid",
                                        },
                                        {
                                            "type": "object",
                                            "additionalProperties": {
                                                "type": "string",
                                            },
                                            "minProperties": 1,
                                        },
                                    ]
                                }
                            },
                            "required": [
                                "$ref",
                            ],
                        },
                    ]
                }

    return schema
