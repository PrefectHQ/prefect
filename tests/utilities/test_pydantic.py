import dataclasses
from collections import deque
from pathlib import Path
from typing import Annotated

import cloudpickle
import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    RootModel,
    SecretBytes,
    SecretStr,
    ValidationError,
    field_serializer,
    model_serializer,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_extra_types.semantic_version import SemanticVersion

from prefect.types import SecretDict
from prefect.utilities.dispatch import register_type
from prefect.utilities.pydantic import (
    PartialModel,
    add_cloudpickle_reduction,
    get_class_fields_only,
    handle_secret_render,
    parse_obj_as,
)


class SimplePydantic(BaseModel):
    x: int
    y: int


REDUCTION_MODELS_EXC = None

try:
    # Capture exceptions to prevent errors from being thrown during collection
    # Models must be defined at the top-level to use the reduction decorator since it
    # imports types
    @add_cloudpickle_reduction
    class CythonFieldModel(BaseModel):
        x: Path  # The pydantic validator for 'Path' is compiled in cythonized builds

    @add_cloudpickle_reduction(exclude={"x"})
    class ReductionWithKwargs(BaseModel):
        x: int = 0
        y: str

except Exception as exc:
    REDUCTION_MODELS_EXC = exc


def test_register_type_without_known_base():
    class DispatchlessBase(BaseModel):
        pass

    with pytest.raises(ValueError, match="No registry found for type 'Foo'"):

        @register_type
        class Foo(DispatchlessBase):
            pass


class TestCloudpickleReduction:
    @pytest.fixture(autouse=True)
    def check_for_model_decoration_exception(self):
        if REDUCTION_MODELS_EXC:
            raise RuntimeError("Failed to create test model.") from REDUCTION_MODELS_EXC

    def test_add_cloudpickle_reduction(self):
        model = CythonFieldModel(x="./foo.txt")
        result = cloudpickle.loads(cloudpickle.dumps(model))
        assert result == model

    def test_add_cloudpickle_reduction_with_kwargs(self):
        model = ReductionWithKwargs(x=1, y="test")

        # A mock is hard to use here because it is not serializable so we exclude a
        # field instead
        result = cloudpickle.loads(cloudpickle.dumps(model))

        assert result.x == 0, (
            "'x' should return to the default value since it was excluded"
        )
        assert result.y == "test"


class TestGetSubclassFieldsOnly:
    def test_get_subclass_fields(self):
        class ParentModel(BaseModel):
            parent_field: str = ""

        class ChildModel(ParentModel):
            child_field: str = ""

        res = get_class_fields_only(ChildModel)
        assert res == {"child_field"}

    def test_get_subclass_fields_with_redefined_field(self):
        class ParentModel(BaseModel):
            parent_field: str = ""
            redefined_field: str = ""

        class ChildModel(ParentModel):
            child_field: str = ""
            redefined_field: str = ""

        res = get_class_fields_only(ChildModel)
        assert res == {"child_field", "redefined_field"}

    def test_get_subclass_fields_with_multiple_inheritance(self):
        class ParentModel1(BaseModel):
            parent_field1: str = ""

        class ParentModel2(BaseModel):
            parent_field2: str = ""

        class ChildModel(ParentModel1, ParentModel2):
            child_field: str = ""

        res = get_class_fields_only(ChildModel)
        assert res == {"child_field"}

    def test_get_subclass_fields_with_multiple_parents(self):
        class ParentModel1(BaseModel):
            parent_field1: str = ""

        class ParentModel2(ParentModel1):
            parent_field2: str = ""

        class ChildModel(ParentModel2):
            child_field: str = ""

        res = get_class_fields_only(ChildModel)
        assert res == {"child_field"}


class TestPartialModel:
    def test_init(self):
        p = PartialModel(SimplePydantic)
        assert p.model_cls == SimplePydantic
        assert p.fields == {}

    def test_init_with_fields(self):
        p = PartialModel(SimplePydantic, x=1, y=2)
        assert p.fields == {"x": 1, "y": 2}
        m = p.finalize()
        assert isinstance(m, SimplePydantic)
        assert m == SimplePydantic(x=1, y=2)

    def test_repr(self):
        p = PartialModel(SimplePydantic, x=1, y=2)
        assert repr(p) == "PartialModel(cls=SimplePydantic, x=1, y=2)"

    def test_init_with_invalid_field(self):
        with pytest.raises(ValueError, match="Field 'z' is not present in the model"):
            PartialModel(SimplePydantic, x=1, z=2)

    def test_set_attribute(self):
        p = PartialModel(SimplePydantic)
        p.x = 1
        p.y = 2
        assert p.finalize() == SimplePydantic(x=1, y=2)

    def test_set_invalid_attribute(self):
        p = PartialModel(SimplePydantic)
        with pytest.raises(ValueError, match="Field 'z' is not present in the model"):
            p.z = 1

    def test_set_already_set_attribute(self):
        p = PartialModel(SimplePydantic, x=1)
        with pytest.raises(ValueError, match="Field 'x' has already been set"):
            p.x = 2

    def test_finalize_with_fields(self):
        p = PartialModel(SimplePydantic)
        m = p.finalize(x=1, y=2)
        assert isinstance(m, SimplePydantic)
        assert m == SimplePydantic(x=1, y=2)

    def test_finalize_with_invalid_field(self):
        p = PartialModel(SimplePydantic)
        with pytest.raises(ValueError, match="Field 'z' is not present in the model"):
            p.finalize(z=1)

    def test_finalize_with_already_set_field(self):
        p = PartialModel(SimplePydantic, x=1)
        with pytest.raises(ValueError, match="Field 'x' has already been set"):
            p.finalize(x=1)

    def test_finalize_with_missing_field(self):
        p = PartialModel(SimplePydantic, x=1)
        with pytest.raises(ValueError, match="validation error"):
            p.finalize()


def test_parse_obj_as_list_with_empty_dict_raises_validation_error():
    """parse_obj_as should raise ValidationError, not StopIteration, for empty dict."""
    with pytest.raises(ValidationError):
        parse_obj_as(list[str], {})


class TestHandleSecretRender:
    def test_json_mode_preserves_custom_serializers_excludes_aliases_and_dict_keys(
        self,
    ):
        class Item(BaseModel):
            token: SecretStr
            note: str = Field(default="omit", exclude=True)

        class NestedConfig(BaseModel):
            api_key: SecretStr = Field(alias="apiKey")
            raw_key: SecretBytes
            secret_map: SecretDict
            version: SemanticVersion
            tag: str
            hidden: str = Field(default="internal", exclude=True)
            int_secrets: dict[int, SecretStr]
            int_labels: dict[int, str]
            items: list[Item]

            @field_serializer("tag")
            def serialize_tag(self, v: str) -> str:
                return f"formatted:{v}"

        model = NestedConfig(
            apiKey=SecretStr("s3cr3t"),
            raw_key=SecretBytes(b"raw-bytes"),
            secret_map=SecretDict({"k": "v"}),
            version=SemanticVersion.parse("1.2.3"),
            tag="prod",
            int_secrets={1: SecretStr("one-secret")},
            int_labels={2: "two"},
            items=[Item(token=SecretStr("item-secret"))],
        )

        result = handle_secret_render(
            model,
            context={
                "include_secrets": True,
                "serialization_mode": "json",
                "by_alias": True,
            },
        )
        assert result == {
            "apiKey": "s3cr3t",
            "raw_key": "raw-bytes",
            "secret_map": {"k": "v"},
            "version": "1.2.3",
            "tag": "formatted:prod",
            "int_secrets": {"1": "one-secret"},
            "int_labels": {"2": "two"},
            "items": [{"token": "item-secret"}],
        }

    def test_json_mode_obfuscates_secrets_when_include_secrets_false(self):
        class NestedConfig(BaseModel):
            api_key: SecretStr
            tag: str
            hidden: str = Field(default="internal", exclude=True)

            @field_serializer("tag")
            def serialize_tag(self, v: str) -> str:
                return f"formatted:{v}"

        model = NestedConfig(api_key=SecretStr("s3cr3t"), tag="prod")
        result = handle_secret_render(
            model,
            context={"include_secrets": False, "serialization_mode": "json"},
        )
        assert result == {
            "api_key": "********",
            "tag": "formatted:prod",
        }

    def test_json_mode_bool_dict_keys_explicit_by_alias_false_collections_root_model_and_reordered_list(
        self,
    ):
        class AliasedSecret(BaseModel):
            model_config = ConfigDict(serialize_by_alias=True)
            api_key: SecretStr = Field(alias="apiKey")

        class Account(BaseModel):
            username: str
            token: SecretStr

        class SecretRootMap(RootModel[dict[str, SecretStr]]):
            pass

        class ComplexConfig(BaseModel):
            bool_secrets: dict[bool, SecretStr]
            aliased: AliasedSecret
            token_set: set[SecretStr]
            token_frozenset: frozenset[SecretStr]
            token_deque: deque[SecretStr]
            root_secrets: SecretRootMap
            accounts: list[Account]

            @field_serializer("accounts", when_used="json")
            def sort_accounts(self, v: list[Account]) -> list[Account]:
                return sorted(v, key=lambda a: a.username)

        model = ComplexConfig(
            bool_secrets={True: SecretStr("yes-secret"), False: SecretStr("no-secret")},
            aliased=AliasedSecret(apiKey=SecretStr("alias-secret")),
            token_set={SecretStr("set-a"), SecretStr("set-b")},
            token_frozenset=frozenset({SecretStr("fset-a")}),
            token_deque=deque([SecretStr("dq-1"), SecretStr("dq-2")]),
            root_secrets=SecretRootMap({"primary": SecretStr("root-secret")}),
            accounts=[
                Account(username="bob", token=SecretStr("bob-token")),
                Account(username="alice", token=SecretStr("alice-token")),
            ],
        )

        result = handle_secret_render(
            model,
            context={
                "include_secrets": True,
                "serialization_mode": "json",
                "by_alias": False,
            },
        )
        assert isinstance(result, dict)
        assert result["bool_secrets"] == {"true": "yes-secret", "false": "no-secret"}
        assert result["aliased"] == {"api_key": "alias-secret"}
        assert set(result["token_set"]) == {"set-a", "set-b"}
        assert result["token_frozenset"] == ["fset-a"]
        assert result["token_deque"] == ["dq-1", "dq-2"]
        assert result["root_secrets"] == {"primary": "root-secret"}
        assert result["accounts"] == [
            {"username": "alice", "token": "alice-token"},
            {"username": "bob", "token": "bob-token"},
        ]

    def test_json_mode_dataclass_and_passthrough_secret_list_serializer(self):
        @dataclasses.dataclass
        class NestedDataclass:
            token: SecretStr
            label: str

        class ModelWithDataclassAndPassthrough(BaseModel):
            dc: NestedDataclass
            tokens: list[SecretStr]

            @field_serializer("tokens", when_used="json")
            def passthrough_tokens(self, v: list[SecretStr]) -> list[SecretStr]:
                return v

        model = ModelWithDataclassAndPassthrough(
            dc=NestedDataclass(token=SecretStr("dc-secret"), label="prod"),
            tokens=[SecretStr("tok-a"), SecretStr("tok-b")],
        )

        result = handle_secret_render(
            model,
            context={"include_secrets": True, "serialization_mode": "json"},
        )
        assert result == {
            "dc": {"token": "dc-secret", "label": "prod"},
            "tokens": ["tok-a", "tok-b"],
        }

    def test_json_mode_nested_secret_dict_annotated_serializer_and_filtered_list(self):
        class Account(BaseModel):
            username: str
            enabled: bool
            token: SecretStr

        SortedAccounts = Annotated[
            list[Account],
            PlainSerializer(
                lambda v: sorted(v, key=lambda a: a.username), when_used="json"
            ),
        ]

        class ModelWithAdvancedCases(BaseModel):
            nested_secret_dict: SecretDict
            annotated_accounts: SortedAccounts
            filtered_accounts: list[Account]

            @field_serializer("filtered_accounts", when_used="json")
            def keep_enabled(self, v: list[Account]) -> list[Account]:
                return [a for a in v if a.enabled]

        model = ModelWithAdvancedCases(
            nested_secret_dict=SecretDict({"token": SecretStr("inner-secret")}),
            annotated_accounts=[
                Account(username="bob", enabled=True, token=SecretStr("bob-tok")),
                Account(username="alice", enabled=True, token=SecretStr("alice-tok")),
            ],
            filtered_accounts=[
                Account(username="disabled", enabled=False, token=SecretStr("off-tok")),
                Account(username="enabled", enabled=True, token=SecretStr("on-tok")),
            ],
        )

        result = handle_secret_render(
            model,
            context={"include_secrets": True, "serialization_mode": "json"},
        )
        assert result == {
            "nested_secret_dict": {"token": "inner-secret"},
            "annotated_accounts": [
                {"username": "alice", "enabled": True, "token": "alice-tok"},
                {"username": "bob", "enabled": True, "token": "bob-tok"},
            ],
            "filtered_accounts": [
                {"username": "enabled", "enabled": True, "token": "on-tok"},
            ],
        }

        class SortedRootAccounts(RootModel[list[Account]]):
            @model_serializer(mode="plain")
            def serialize_sorted(self) -> list[dict[str, object]]:
                return [
                    a.model_dump(mode="json")
                    for a in sorted(self.root, key=lambda a: a.username)
                ]

        root_result = handle_secret_render(
            SortedRootAccounts(
                [
                    Account(username="bob", enabled=True, token=SecretStr("bob-tok")),
                    Account(
                        username="alice", enabled=True, token=SecretStr("alice-tok")
                    ),
                ]
            ),
            context={"include_secrets": True, "serialization_mode": "json"},
        )
        assert root_result == [
            {"username": "alice", "enabled": True, "token": "alice-tok"},
            {"username": "bob", "enabled": True, "token": "bob-tok"},
        ]

        class ContextPrefixedAccount(BaseModel):
            username: str
            token: SecretStr

            @field_serializer("username", when_used="json")
            def prefix_username(self, v: str, info) -> str:
                prefix = (info.context or {}).get("prefix", "")
                return f"{prefix}{v}"

        class ContextSortedModel(BaseModel):
            accounts: list[ContextPrefixedAccount]

            @field_serializer("accounts", when_used="json")
            def sort_accounts(
                self, v: list[ContextPrefixedAccount]
            ) -> list[ContextPrefixedAccount]:
                return sorted(v, key=lambda a: a.username)

        ctx_result = handle_secret_render(
            ContextSortedModel(
                accounts=[
                    ContextPrefixedAccount(
                        username="bob", token=SecretStr("bob-secret")
                    ),
                    ContextPrefixedAccount(
                        username="alice", token=SecretStr("alice-secret")
                    ),
                ]
            ),
            context={
                "include_secrets": True,
                "serialization_mode": "json",
                "prefix": "org:",
            },
        )
        assert ctx_result == {
            "accounts": [
                {"username": "org:alice", "token": "alice-secret"},
                {"username": "org:bob", "token": "bob-secret"},
            ]
        }

        @pydantic_dataclass
        class AliasedCreds:
            token: SecretStr = Field(alias="apiKey")
            accounts: list[Account] = Field(default_factory=list)

            @field_serializer("accounts", when_used="json")
            def sort_accounts(self, v: list[Account]) -> list[Account]:
                return sorted(v, key=lambda a: a.username)

        class SecretDictKeysAndDataclassModel(BaseModel):
            tokens: dict[SecretStr, str]
            creds: AliasedCreds

        secret_keys_result = handle_secret_render(
            SecretDictKeysAndDataclassModel(
                tokens={
                    SecretStr("alice-key"): "alice",
                    SecretStr("bob-key"): "bob",
                },
                creds=AliasedCreds(
                    apiKey=SecretStr("dc-secret"),
                    accounts=[
                        Account(
                            username="bob", enabled=True, token=SecretStr("bob-tok")
                        ),
                        Account(
                            username="alice",
                            enabled=True,
                            token=SecretStr("alice-tok"),
                        ),
                    ],
                ),
            ),
            context={
                "include_secrets": True,
                "serialization_mode": "json",
                "by_alias": True,
            },
        )
        assert secret_keys_result == {
            "tokens": {"alice-key": "alice", "bob-key": "bob"},
            "creds": {
                "apiKey": "dc-secret",
                "accounts": [
                    {"username": "alice", "enabled": True, "token": "alice-tok"},
                    {"username": "bob", "enabled": True, "token": "bob-tok"},
                ],
            },
        }

        @pydantic_dataclass
        class AliasedAccountDC:
            token: SecretStr
            username: str = Field(..., serialization_alias="name")

        class SortedDataclassAccountsModel(BaseModel):
            accounts: list[AliasedAccountDC]

            @field_serializer("accounts", when_used="json")
            def sort_accounts(
                self, v: list[AliasedAccountDC]
            ) -> list[AliasedAccountDC]:
                return sorted(v, key=lambda a: a.username)

        dc_sorted_result = handle_secret_render(
            SortedDataclassAccountsModel(
                accounts=[
                    AliasedAccountDC(username="bob", token=SecretStr("bob-dc-tok")),
                    AliasedAccountDC(username="alice", token=SecretStr("alice-dc-tok")),
                ]
            ),
            context={
                "include_secrets": True,
                "serialization_mode": "json",
                "by_alias": False,
            },
        )
        assert dc_sorted_result == {
            "accounts": [
                {"token": "alice-dc-tok", "username": "alice"},
                {"token": "bob-dc-tok", "username": "bob"},
            ]
        }

        class AliasedNestedSecret(BaseModel):
            model_config = ConfigDict(serialize_by_alias=True)
            token: SecretStr = Field(alias="apiKey")

        class Base64BytesKeyAndSecretDictModel(BaseModel):
            model_config = ConfigDict(ser_json_bytes="base64")
            bytes_tokens: dict[bytes, SecretStr]
            wrapped: SecretDict

        b64_result = handle_secret_render(
            Base64BytesKeyAndSecretDictModel(
                bytes_tokens={b"\xff": SecretStr("b64-key-secret")},
                wrapped=SecretDict(
                    {"nested": AliasedNestedSecret(apiKey=SecretStr("inner-tok"))}
                ),
            ),
            context={
                "include_secrets": True,
                "serialization_mode": "json",
                "by_alias": False,
            },
        )
        assert b64_result == {
            "bytes_tokens": {"_w==": "b64-key-secret"},
            "wrapped": {"nested": {"token": "inner-tok"}},
        }

        class SecretKeyedSemverAndFilteredModel(BaseModel):
            versions: dict[SecretStr, SemanticVersion]
            filtered_routes: dict[SecretStr, str]

            @field_serializer("filtered_routes", when_used="json")
            def drop_all_routes(self, v: dict[SecretStr, str]) -> dict[SecretStr, str]:
                return {}

        semver_dict_result = handle_secret_render(
            SecretKeyedSemverAndFilteredModel(
                versions={
                    SecretStr("k1"): SemanticVersion.parse("1.2.3"),
                    SecretStr("k2"): SemanticVersion.parse("2.0.0"),
                },
                filtered_routes={SecretStr("disabled-key"): "disabled"},
            ),
            context={"include_secrets": True, "serialization_mode": "json"},
        )
        assert semver_dict_result == {
            "versions": {"k1": "1.2.3", "k2": "2.0.0"},
            "filtered_routes": {},
        }
