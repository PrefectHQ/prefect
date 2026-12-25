import pytest
from pydantic import BaseModel

from prefect.utilities.schema_tools.hydration import (
    HydrationContext,
    InvalidJinja,
    InvalidJSON,
    InvalidPrefectKind,
    InvalidVariableName,
    TemplateNotFound,
    ValidJinja,
    ValueNotFound,
    WorkspaceVariable,
    WorkspaceVariableNotFound,
    hydrate,
)


class HydrationChildModel(BaseModel):
    count: int


class HydrationModel(BaseModel):
    name: str
    child: HydrationChildModel


class TestHydratePassThrough:
    # Hydrating without a `__prefect_kind` should just leave
    # all the values as is.
    @pytest.mark.parametrize(
        "input_object",
        [
            # Simple pass-through cases
            ({"param": None}),
            ({"param": 10}),
            ({"param": "hello"}),
            ({"param": [1, 2, 3]}),
            ({"param": {"key": "value"}}),
            ({"param": {"value": 10}}),
            ({"param": {"value": "hello"}}),
            ({"param": {"value": [1, 2, 3]}}),
            ({"param": {"value": {"key": "value"}}}),
            # Nested object
            ({"value": {"nested": {"another_key": "another_value"}}},),
            # Cases where value is missing
            ({"param": {}}, {"param": {}}),
            ({}, {}),
        ],
    )
    def test_hydrate_basic(self, input_object):
        assert hydrate(input_object) == input_object

    def test_hydrate_unregistered_prefect_kind(self):
        """We pass through the `value` key of any unrecognized `__prefect_kind`."""
        assert (
            hydrate({"__prefect_kind": "never-heard-of-it", "value": "hello"})
            == "hello"
        )


class TestHydrateRaiseOnError:
    async def test_dont_raise_if_error(self):
        values = {"param": {"__prefect_kind": "none"}}

        res = hydrate(values, ctx=HydrationContext(raise_on_error=False))
        assert res == {"param": ValueNotFound()}

    async def test_raise_if_error(self):
        values = {"param": {"__prefect_kind": "none"}}

        with pytest.raises(ValueNotFound) as exc:
            hydrate(values, ctx=HydrationContext(raise_on_error=True))
        assert str(exc.value) == "Missing 'value' key in __prefect object"

    async def test_dont_raise_if_no_error(self):
        values = {"param": {"__prefect_kind": "none", "value": "5"}}

        hydrate(values, ctx=HydrationContext(raise_on_error=False))


class TestHydrateWithNonStringPrefectKind:
    @pytest.mark.parametrize(
        "kind, detail",
        [([], "expected a string, got list"), ({}, "expected a string, got dict")],
        ids=["list", "dict"],
    )
    def test_hydrate_returns_error(self, kind: object, detail: str):
        assert hydrate({"param": {"__prefect_kind": kind, "value": "hello"}}) == {
            "param": InvalidPrefectKind(detail=detail)
        }

    @pytest.mark.parametrize(
        "kind, detail",
        [([], "expected a string, got list"), ({}, "expected a string, got dict")],
        ids=["list", "dict"],
    )
    def test_hydrate_raises_error(self, kind: object, detail: str):
        with pytest.raises(InvalidPrefectKind) as exc:
            hydrate(
                {"param": {"__prefect_kind": kind, "value": "hello"}},
                ctx=HydrationContext(raise_on_error=True),
            )
        assert str(exc.value) == f"Invalid __prefect_kind: {detail}"

    @pytest.mark.parametrize("kind", [1, None], ids=["int", "none"])
    def test_hydrate_passes_value_through(self, kind: object):
        """Like unrecognized string kinds, these pass `value` through."""
        assert hydrate({"param": {"__prefect_kind": kind, "value": "hello"}}) == {
            "param": "hello"
        }


class TestHydrateWithNonePrefectKind:
    @pytest.mark.parametrize(
        "input_object, expected_output",
        [
            # __prefect_kind set to None, should be a simple pass-through
            ({"param": {"__prefect_kind": "none", "value": None}}, {"param": None}),
            ({"param": {"__prefect_kind": "none", "value": 10}}, {"param": 10}),
            (
                {"param": {"__prefect_kind": "none", "value": "hello"}},
                {"param": "hello"},
            ),
            (
                {"param": {"__prefect_kind": "none", "value": [1, 2, 3]}},
                {"param": [1, 2, 3]},
            ),
            (
                {"param": {"__prefect_kind": "none", "value": {"key": "value"}}},
                {"param": {"key": "value"}},
            ),
            # Complex objects with __prefect_kind set to "none"
            (
                {
                    "param": {
                        "__prefect_kind": "none",
                        "value": {"nested": {"another_key": "another_value"}},
                    }
                },
                {"param": {"nested": {"another_key": "another_value"}}},
            ),
            # Nested "none" __prefect_kinds
            (
                {
                    "param": {
                        "__prefect_kind": "none",
                        "value": {
                            "hello": "world",
                            "goodbye": {"__prefect_kind": "none", "value": "moon"},
                        },
                    }
                },
                {"param": {"hello": "world", "goodbye": "moon"}},
            ),
            ({"param": {"__prefect_kind": "none"}}, {"param": ValueNotFound()}),
        ],
    )
    def test_hydrate_with_null_prefect_kind(self, input_object, expected_output):
        assert hydrate(input_object) == expected_output


class TestHydrateWithJsonPrefectKind:
    @pytest.mark.parametrize(
        "input_object, expected_output",
        [
            # __prefect_kind set to "json", JSON string should be parsed
            (
                {"param": {"__prefect_kind": "json", "value": '{"key": "value"}'}},
                {"param": {"key": "value"}},
            ),
            (
                {
                    "param": {
                        "__prefect_kind": "json",
                        "value": '{"nested": {"another_key": "another_value"}}',
                    }
                },
                {"param": {"nested": {"another_key": "another_value"}}},
            ),
            # JSON string with line breaks and formatting
            (
                {
                    "param": {
                        "__prefect_kind": "json",
                        "value": '{\n  "key": "value",\n  "nested": {\n    "another_key": "another_value"\n  }\n}',
                    }
                },
                {"param": {"key": "value", "nested": {"another_key": "another_value"}}},
            ),
            # JSON string containing `__prefect_kind` which should be treated as a regular field
            (
                {
                    "param": {
                        "__prefect_kind": "json",
                        "value": '{"__prefect_kind": "some_value", "key": "value"}',
                    }
                },
                {"param": {"__prefect_kind": "some_value", "key": "value"}},
            ),
            # Invalid JSON
            (
                {
                    "param": {
                        "__prefect_kind": "json",
                        "value": '{"key": unquotedvalue}',
                    }
                },
                {
                    "param": InvalidJSON(
                        detail="Expecting value: line 1 column 9 (char 8)"
                    )
                },
            ),
            # Non-string values are passed through directly
            (
                {"param": {"__prefect_kind": "json", "value": 12346}},
                {"param": 12346},
            ),
            # Cases where __prefect_kind is "json", but value is missing
            ({"param": {"__prefect_kind": "json"}}, {}),
            ({"__prefect_kind": "json"}, {}),
        ],
    )
    def test_hydrate_with_json_prefect_kind(self, input_object, expected_output):
        assert hydrate(input_object) == expected_output


class TestHydrateWithJinjaPrefectKind:
    @pytest.mark.parametrize(
        "input_object, expected_output",
        [
            # Valid Jinja template
            (
                {"param": {"__prefect_kind": "jinja", "template": "Hello {{ name }}"}},
                {"param": ValidJinja("Hello {{ name }}")},
            ),
            # Jinja template with syntax error
            (
                {"param": {"__prefect_kind": "jinja", "template": "Hello {{ name"}},
                {
                    "param": InvalidJinja(
                        "unexpected end of template, expected 'end of print statement'."
                    )
                },
            ),
            # Security error in Jinja template
            (
                {
                    "param": {
                        "__prefect_kind": "jinja",
                        "template": """
                        {% for i in range(1) %}
                            Level 1
                            {% for j in range(1) %}
                                Level 2
                                    {% for k in range(1) %}
                                        Level 3
                                    {% endfor %}
                            {% endfor %}
                        {% endfor %}
                        """,
                    }
                },
                {
                    "param": InvalidJinja(
                        "Contains nested for loops at a depth of 3. Templates can nest for loops no more than 2 loops deep."
                    )
                },
            ),
            # Missing template
            (
                {"param": {"__prefect_kind": "jinja"}},
                {"param": TemplateNotFound()},
            ),
        ],
    )
    def test_hydrate_with_jinja_prefect_kind(self, input_object, expected_output):
        assert hydrate(input_object) == expected_output

    def test_render_jinja(self):
        values = {"param": {"__prefect_kind": "jinja", "template": "Hello {{ name }}"}}

        ctx = HydrationContext(render_jinja=False, jinja_context={"name": "world"})
        assert hydrate(values, ctx) == {"param": ValidJinja("Hello {{ name }}")}

        # render
        ctx = HydrationContext(render_jinja=True, jinja_context={"name": "world"})
        assert hydrate(values, ctx) == {"param": "Hello world"}

        # render with no jinja_context
        ctx = HydrationContext(render_jinja=True, jinja_context={})
        assert hydrate(values, ctx) == {"param": "Hello "}

    @pytest.mark.parametrize(
        "template, jinja_context, expected",
        [
            # Jinja kind always returns strings — no type coercion.
            # Use json+jinja wrapping for type-preserving round-trips.
            ("{{ value }}", {"value": 42}, "42"),
            ("{{ value }}", {"value": 3.14}, "3.14"),
            ("{{ value }}", {"value": "hello"}, "hello"),
            ("Hello {{ name }}", {"name": "world"}, "Hello world"),
            ("{{ value }}", {"value": -5}, "-5"),
            ("{{ value }}", {"value": 0}, "0"),
        ],
    )
    def test_render_jinja_returns_strings(self, template, jinja_context, expected):
        """Standalone jinja kind always returns rendered strings."""
        values = {"param": {"__prefect_kind": "jinja", "template": template}}
        ctx = HydrationContext(render_jinja=True, jinja_context=jinja_context)
        result = hydrate(values, ctx)
        assert result["param"] == expected
        assert isinstance(result["param"], str)

    def test_render_jinja_error_returns_invalid_jinja(self):
        """Template render errors in the jinja_handler should return InvalidJinja
        placeholders, not raise exceptions."""
        values = {
            "param": {
                "__prefect_kind": "jinja",
                "template": "{{ foo.bar.baz() }}",
            }
        }
        ctx = HydrationContext(render_jinja=True, jinja_context={})
        result = hydrate(values, ctx)
        assert isinstance(result["param"], InvalidJinja)

    def test_render_jinja_error_raises_with_raise_on_error(self):
        """Template render errors with raise_on_error=True should raise
        HydrationError (InvalidJinja)."""
        values = {
            "param": {
                "__prefect_kind": "jinja",
                "template": "{{ foo.bar.baz() }}",
            }
        }
        ctx = HydrationContext(render_jinja=True, raise_on_error=True, jinja_context={})
        with pytest.raises(InvalidJinja):
            hydrate(values, ctx)

    @pytest.mark.parametrize("render_jinja", [False, True])
    @pytest.mark.parametrize(
        "template, detail",
        [
            (123, "expected a string, got int"),
            (["a"], "expected a string, got list"),
            ({"a": 1}, "expected a string, got dict"),
            (None, "expected a string, got NoneType"),
            (True, "expected a string, got bool"),
            (
                {"__prefect_kind": "json", "value": "123"},
                "expected a string, got int",
            ),
        ],
        ids=["int", "list", "dict", "none", "bool", "nested-json-int"],
    )
    def test_non_string_template_returns_error(
        self, template: object, detail: str, render_jinja: bool
    ):
        ctx = HydrationContext(render_jinja=render_jinja)
        assert hydrate(
            {"param": {"__prefect_kind": "jinja", "template": template}}, ctx
        ) == {"param": InvalidJinja(detail=detail)}

    @pytest.mark.parametrize(
        "template, detail",
        [
            (123, "expected a string, got int"),
            (["a"], "expected a string, got list"),
            (
                {"__prefect_kind": "json", "value": "123"},
                "expected a string, got int",
            ),
        ],
        ids=["int", "list", "nested-json-int"],
    )
    def test_non_string_template_raises_error(self, template: object, detail: str):
        with pytest.raises(InvalidJinja) as exc:
            hydrate(
                {"param": {"__prefect_kind": "jinja", "template": template}},
                ctx=HydrationContext(raise_on_error=True, render_jinja=True),
            )
        assert str(exc.value) == f"Invalid jinja: {detail}"


class TestHydrateWithWorkspaceVariablePrefectKind:
    @pytest.mark.parametrize(
        "input_object, expected_output, ctx",
        [
            # Cases where __prefect_kind is "workspace_variable",
            # but "variable_name"" is missing
            (
                {"param": {"__prefect_kind": "workspace_variable"}},
                {},
                HydrationContext(),
            ),
            ({"__prefect_kind": "workspace_variable"}, {}, HydrationContext()),
            # variable not found in context and we don't render it
            # we just assume it's fine
            (
                {
                    "param": {
                        "__prefect_kind": "workspace_variable",
                        "variable_name": "my-var",
                    }
                },
                {"param": WorkspaceVariable("my-var")},
                HydrationContext(render_workspace_variables=False),
            ),
            # variable exists in context and we don't render it
            #
            (
                {
                    "param": {
                        "__prefect_kind": "workspace_variable",
                        "variable_name": "my-var",
                    }
                },
                {"param": WorkspaceVariable("my-var")},
                HydrationContext(
                    workspace_variables={"my-var": "my-value"},
                    render_workspace_variables=False,
                ),
            ),
            # variable not found in context and we render it
            (
                {
                    "param": {
                        "__prefect_kind": "workspace_variable",
                        "variable_name": "my-var",
                    }
                },
                {"param": WorkspaceVariableNotFound("my-var")},
                HydrationContext(render_workspace_variables=True),
            ),
            # variable exists in context and we render it
            (
                {
                    "param": {
                        "__prefect_kind": "workspace_variable",
                        "variable_name": "my-var",
                    }
                },
                {"param": "my-value"},
                HydrationContext(
                    workspace_variables={"my-var": "my-value"},
                    render_workspace_variables=True,
                ),
            ),
        ],
    )
    def test_hydrate_with_null_prefect_kind(self, input_object, expected_output, ctx):
        hydrated_value = hydrate(input_object, ctx)
        assert hydrated_value == expected_output

    @pytest.mark.parametrize("render_workspace_variables", [False, True])
    @pytest.mark.parametrize(
        "variable_name, detail",
        [
            (["a"], "expected a string, got list"),
            ({"a": 1}, "expected a string, got dict"),
            (123, "expected a string, got int"),
            (None, "expected a string, got NoneType"),
            (True, "expected a string, got bool"),
            (
                {"__prefect_kind": "json", "value": '["a"]'},
                "expected a string, got list",
            ),
        ],
        ids=["list", "dict", "int", "none", "bool", "nested-json-list"],
    )
    def test_non_string_variable_name_returns_error(
        self,
        variable_name: object,
        detail: str,
        render_workspace_variables: bool,
    ):
        ctx = HydrationContext(render_workspace_variables=render_workspace_variables)
        assert hydrate(
            {
                "param": {
                    "__prefect_kind": "workspace_variable",
                    "variable_name": variable_name,
                }
            },
            ctx,
        ) == {"param": InvalidVariableName(detail=detail)}

    @pytest.mark.parametrize(
        "variable_name, detail",
        [
            (["a"], "expected a string, got list"),
            ({"a": 1}, "expected a string, got dict"),
            (123, "expected a string, got int"),
            (
                {"__prefect_kind": "json", "value": '["a"]'},
                "expected a string, got list",
            ),
        ],
        ids=["list", "dict", "int", "nested-json-list"],
    )
    def test_non_string_variable_name_raises_error(
        self, variable_name: object, detail: str
    ):
        with pytest.raises(InvalidVariableName) as exc:
            hydrate(
                {
                    "param": {
                        "__prefect_kind": "workspace_variable",
                        "variable_name": variable_name,
                    }
                },
                ctx=HydrationContext(
                    raise_on_error=True, render_workspace_variables=True
                ),
            )
        assert str(exc.value) == f"Invalid variable_name: {detail}"


class TestNestedHydration:
    @pytest.mark.parametrize(
        "input_object, expected_output, ctx",
        [
            (
                # The workspace variable is resolved first.
                # It returns a jinja template that renders
                # and outputs a JSON string of '"4"'.
                # the JSON string is then decoded to give
                # an actual integer value.
                {
                    "param": {
                        "__prefect_kind": "json",
                        "value": {
                            "__prefect_kind": "jinja",
                            "template": {
                                "__prefect_kind": "workspace_variable",
                                "variable_name": "2_plus_2",
                            },
                        },
                    }
                },
                {"param": 4},
                HydrationContext(
                    render_jinja=True,
                    render_workspace_variables=True,
                    workspace_variables={"2_plus_2": "{{ (2 + 2) | tojson }}"},
                ),
            ),
        ],
    )
    def test_nested_hydration(self, input_object, expected_output, ctx):
        assert hydrate(input_object, ctx) == expected_output

    @pytest.mark.parametrize(
        "input_object, expected_output, ctx",
        [
            (
                {
                    "my_object": {
                        "__prefect_kind": "json",
                        "value": {
                            "__prefect_kind": "jinja",
                            "template": "{{ event.payload.body | tojson }}",
                        },
                    }
                },
                {"my_object": {"json_key": "json_value"}},
                HydrationContext(
                    jinja_context={
                        "event": {"payload": {"body": {"json_key": "json_value"}}}
                    },
                    render_jinja=True,
                ),
            ),
        ],
    )
    def test_extract_an_object(self, input_object, expected_output, ctx):
        assert hydrate(input_object, ctx) == expected_output

    @pytest.mark.parametrize(
        "jinja_context, expected",
        [
            # Integer preserved via json+jinja+tojson round-trip
            ({"value": 42}, {"param": 42}),
            # Float preserved
            ({"value": 3.14}, {"param": 3.14}),
            # Boolean preserved
            ({"value": True}, {"param": True}),
            ({"value": False}, {"param": False}),
            # Null preserved
            ({"value": None}, {"param": None}),
            # String preserved
            ({"value": "hello"}, {"param": "hello"}),
            # Negative integer
            ({"value": -5}, {"param": -5}),
            # List preserved
            ({"value": [1, 2, 3]}, {"param": [1, 2, 3]}),
            # Dict preserved
            ({"value": {"a": 1}}, {"param": {"a": 1}}),
            # Pydantic models are converted to JSON-compatible values
            (
                {
                    "value": HydrationModel(
                        name="marvin", child=HydrationChildModel(count=42)
                    )
                },
                {"param": {"name": "marvin", "child": {"count": 42}}},
            ),
            # Pydantic models are converted inside containers
            (
                {
                    "value": {
                        "models": [
                            HydrationModel(
                                name="marvin", child=HydrationChildModel(count=42)
                            )
                        ]
                    }
                },
                {"param": {"models": [{"name": "marvin", "child": {"count": 42}}]}},
            ),
        ],
    )
    def test_json_jinja_tojson_preserves_types(self, jinja_context, expected):
        """json+jinja with tojson preserves original types through round-trip."""
        input_object = {
            "param": {
                "__prefect_kind": "json",
                "value": {
                    "__prefect_kind": "jinja",
                    "template": "{{ value | tojson }}",
                },
            }
        }
        ctx = HydrationContext(render_jinja=True, jinja_context=jinja_context)
        assert hydrate(input_object, ctx) == expected

    @pytest.mark.parametrize(
        "input_object, expected_output, ctx",
        [
            (
                {
                    "my_object": {
                        "__prefect_kind": "json",
                        "value": {
                            "__prefect_kind": "jinja",
                            "template": "{{ event.payload.body | tojson }}",
                        },
                    }
                },
                {"my_object": ValidJinja("{{ event.payload.body | tojson }}")},
                HydrationContext(
                    jinja_context={
                        "event": {"payload": {"body": {"json_key": "json_value"}}}
                    },
                    render_jinja=False,
                ),
            ),
        ],
    )
    def test_placeholders_bubble_up(self, input_object, expected_output, ctx):
        # render_jinja=False, so the jinja template is not rendered.
        # If the parent __prefect_kind sees a Placeholder, it should just continue to bubble
        # the Placeholder up the chain.
        assert hydrate(input_object, ctx) == expected_output
