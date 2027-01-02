"""Tests for client-side automation schema validation and deserialization."""

import json
import uuid
from datetime import timedelta
from typing import Any

import jsonschema
import pytest
from pydantic import ValidationError

from prefect.events.actions import (
    PauseWorkPool,
    ResumeWorkPool,
    RunDeployment,
    UnknownAction,
)
from prefect.events.schemas.automations import (
    Automation,
    AutomationCore,
    CompoundTrigger,
    EventTrigger,
    MetricTrigger,
    MetricTriggerQuery,
    Posture,
    PrefectMetric,
    SequenceTrigger,
)
from prefect.events.schemas.deployment_triggers import (
    DeploymentCompoundTrigger,
    DeploymentSequenceTrigger,
)


def test_metric_trigger_deserialization():
    """Test that metric triggers can be deserialized from API-like data (issue #18747)."""
    test_data = {
        "id": str(uuid.uuid4()),
        "name": "Test Metric Automation",
        "description": "Test metric trigger validation",
        "enabled": True,
        "trigger": {
            "type": "metric",
            "posture": "Metric",
            "metric": {
                "name": "duration",
                "threshold": 100.0,
                "operator": ">",
                "range": 300.0,
                "firing_for": 300.0,
            },
            "match": {"prefect.resource.id": "prefect.flow-run.*"},
        },
        "actions": [],
    }

    automation = Automation.model_validate(test_data)

    assert isinstance(automation.trigger, MetricTrigger)
    assert automation.trigger.type == "metric"
    assert automation.trigger.posture == Posture.Metric

    assert automation.trigger.metric.name.value == "duration"
    assert automation.trigger.metric.threshold == 100.0
    assert automation.trigger.metric.operator.value == ">"


def test_metric_trigger_round_trip():
    """Test that metric triggers can be serialized and deserialized."""
    automation = Automation(
        id=uuid.uuid4(),
        name="Test Metric Automation",
        description="Test",
        enabled=True,
        trigger=MetricTrigger(
            posture=Posture.Metric,
            metric=MetricTriggerQuery(
                name="successes",
                threshold=10,
                operator="<",
                range=600.0,
                firing_for=300.0,
            ),
            match={"prefect.resource.id": "prefect.flow-run.*"},
        ),
        actions=[],
    )

    data = automation.model_dump()
    restored = Automation.model_validate(data)

    assert isinstance(restored.trigger, MetricTrigger)
    assert restored.trigger.type == "metric"
    assert restored.trigger.metric.name.value == "successes"
    assert restored.trigger.metric.threshold == 10


def test_trigger_type_discrimination_with_metric():
    """Test that the discriminator correctly identifies metric triggers."""
    data_with_type = {
        "id": str(uuid.uuid4()),
        "name": "Test",
        "trigger": {
            "type": "metric",
            "posture": "Metric",
            "metric": {
                "name": "lateness",
                "threshold": 5,
                "operator": ">",
                "range": 300.0,
                "firing_for": 300.0,
            },
        },
        "actions": [],
    }

    automation = Automation.model_validate(data_with_type)
    assert isinstance(automation.trigger, MetricTrigger)
    assert automation.trigger.type == "metric"


@pytest.mark.parametrize("mode", ["validation", "serialization"])
@pytest.mark.parametrize("field", ["range", "firing_for"])
def test_metric_trigger_query_duration_schemas_publish_their_lower_bound(
    field: str, mode: str
):
    schema = MetricTriggerQuery.model_json_schema(mode=mode)["properties"][field]
    validator = jsonschema.Draft202012Validator(schema)

    assert not validator.is_valid(299)
    assert validator.is_valid(300)


class TestUnknownActions:
    """Prefect Cloud can return action types that this version does not know
    about, such as ones added to Cloud after this release"""

    @staticmethod
    def automation_data(**actions: list[dict]) -> dict:
        return {
            "id": str(uuid.uuid4()),
            "name": "Automation with an unknown action",
            "trigger": {"type": "event", "posture": "Reactive", "expect": ["x"]},
            "actions": [],
            **actions,
        }

    def test_unknown_action_type_is_read_as_unknown_action(self):
        email = {
            "type": "send-email-notification",
            "emails": ["ops@example.com"],
            "subject": "Flow run failed",
            "body": "{{ flow_run.name }} failed",
        }
        automation = Automation.model_validate(
            self.automation_data(
                actions=[email, {"type": "run-deployment", "source": "inferred"}]
            )
        )

        unknown, known = automation.actions
        assert isinstance(unknown, UnknownAction)
        assert unknown.type == "send-email-notification"
        assert unknown.model_dump() == email
        assert unknown.describe_for_cli() == "Send email notification"
        assert isinstance(known, RunDeployment)

    def test_unknown_action_types_in_every_action_list(self):
        automation = Automation.model_validate(
            self.automation_data(
                actions=[{"type": "send-email-notification"}],
                actions_on_trigger=[{"type": "sla-violation"}],
                actions_on_resolve=[{"type": "pause-schedule-for-flow-run"}],
            )
        )

        assert isinstance(automation.actions[0], UnknownAction)
        assert isinstance(automation.actions_on_trigger[0], UnknownAction)
        assert isinstance(automation.actions_on_resolve[0], UnknownAction)

    def test_unknown_action_round_trips_unchanged(self):
        """`Automation.update` sends the automation back as an `AutomationCore`
        built from `model_dump`, so an unknown action must survive that"""
        sent = {
            "type": "send-email-notification",
            "emails": ["ops@example.com", "oncall@example.com"],
            "subject": "Flow run failed",
            "body": "{{ flow_run.name }} failed",
            "nested": {"key": ["value"]},
        }
        automation = Automation.model_validate(self.automation_data(actions=[sent]))

        core = AutomationCore(**automation.model_dump(exclude={"id", "owner_resource"}))

        assert isinstance(core.actions[0], UnknownAction)
        assert core.model_dump(mode="json")["actions"] == [sent]

    def test_invalid_known_action_still_fails_validation(self):
        """A known type with invalid fields is an error, not an unknown action"""
        with pytest.raises(ValidationError, match="deployment_id is required"):
            Automation.model_validate(
                self.automation_data(
                    actions=[{"type": "run-deployment", "source": "selected"}]
                )
            )

    def test_unknown_action_rejects_a_known_type(self):
        with pytest.raises(ValidationError, match="known action type"):
            UnknownAction(type="run-deployment")


ACTION_LISTS = ("actions", "actions_on_trigger", "actions_on_resolve")


class TestUnknownMetricNames:
    """Prefect Cloud can return metric triggers on metrics that this version does
    not know about, such as `volume` and the SLA metrics"""

    @staticmethod
    def metric_trigger(name: str) -> dict[str, Any]:
        return {
            "type": "metric",
            "posture": "Metric",
            "match": {},
            "match_related": {},
            "metric": {
                "name": name,
                "threshold": 1.0,
                "operator": "<",
                "range": 86400.0,
                "firing_for": 3600.0,
            },
        }

    @staticmethod
    def automation_data(trigger: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(uuid.uuid4()),
            "name": "Automation with an unknown metric",
            "trigger": trigger,
            "actions": [{"type": "do-nothing"}],
        }

    @pytest.mark.parametrize(
        "name", ["volume", "sla_violations", "sla_violations_by_severity"]
    )
    def test_unknown_metric_name_is_read_as_a_string(self, name: str):
        automation = Automation.model_validate(
            self.automation_data(self.metric_trigger(name))
        )

        assert isinstance(automation.trigger, MetricTrigger)
        assert automation.trigger.metric.name == name
        assert not isinstance(automation.trigger.metric.name, PrefectMetric)

    def test_known_metric_name_is_still_a_prefect_metric(self):
        automation = Automation.model_validate_json(
            json.dumps(self.automation_data(self.metric_trigger("lateness")))
        )

        assert isinstance(automation.trigger, MetricTrigger)
        assert automation.trigger.metric.name is PrefectMetric.lateness

    def test_unknown_metric_name_in_a_nested_trigger(self):
        trigger = {
            "type": "compound",
            "require": "any",
            "within": 300,
            "triggers": [
                {
                    "type": "sequence",
                    "within": 300,
                    "triggers": [
                        {"type": "event", "posture": "Reactive", "expect": ["x"]},
                        self.metric_trigger("volume"),
                    ],
                }
            ],
        }

        automation = Automation.model_validate(self.automation_data(trigger))

        assert isinstance(automation.trigger, CompoundTrigger)
        sequence = automation.trigger.triggers[0]
        assert isinstance(sequence, SequenceTrigger)
        metric = sequence.triggers[1]
        assert isinstance(metric, MetricTrigger)
        assert metric.metric.name == "volume"

    def test_unknown_metric_name_round_trips_unchanged(self):
        """`Automation.update` sends the automation back as an `AutomationCore`
        built from `model_dump`, so an unknown metric name must survive that"""
        sent = self.metric_trigger("sla_violations_by_severity")
        automation = Automation.model_validate(self.automation_data(sent))

        core = AutomationCore(**automation.model_dump(exclude={"id", "owner_resource"}))

        assert core.model_dump(mode="json")["trigger"]["metric"] == sent["metric"]

    def test_unknown_metric_name_describes_for_cli(self):
        automation = Automation.model_validate(
            self.automation_data(self.metric_trigger("volume"))
        )

        assert "Metric: volume < 1.0" in automation.trigger.describe_for_cli()


class TestActionJSONSchema:
    """The generated JSON schema must accept the same actions as runtime parsing"""

    @staticmethod
    def automation_data(action_list: str, action: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": "example",
            "trigger": {"type": "event", "posture": "Reactive"},
            "actions": [],
            action_list: [action],
        }

    @staticmethod
    def schema_errors(data: dict[str, Any]) -> list[jsonschema.ValidationError]:
        validator = jsonschema.Draft202012Validator(AutomationCore.model_json_schema())
        return list(validator.iter_errors(data))

    @pytest.mark.parametrize("action_list", ACTION_LISTS)
    @pytest.mark.parametrize(
        "action",
        [
            {"type": "do-nothing"},
            {"type": "run-deployment", "source": "inferred"},
            {
                "type": "send-email-notification",
                "emails": ["ops@example.com"],
                "nested": {"key": ["value"]},
            },
        ],
        ids=["do-nothing", "run-deployment", "unknown"],
    )
    def test_valid_actions_match_the_schema(
        self, action_list: str, action: dict[str, Any]
    ):
        data = self.automation_data(action_list, action)

        core = AutomationCore.model_validate(data)

        assert self.schema_errors(data) == []
        assert self.schema_errors(core.model_dump(mode="json")) == []

    @pytest.mark.parametrize("action_list", ACTION_LISTS)
    def test_known_type_with_invalid_fields_does_not_match_the_schema(
        self, action_list: str
    ):
        data = self.automation_data(
            action_list, {"type": "change-flow-run-state", "state": 123}
        )

        with pytest.raises(ValidationError):
            AutomationCore.model_validate(data)
        assert self.schema_errors(data) != []


@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_event_trigger_within_schema_publishes_its_lower_bound(mode: str):
    within = EventTrigger.model_json_schema(mode=mode)["properties"]["within"]
    validator = jsonschema.Draft202012Validator(within)

    assert not validator.is_valid(-5)
    assert validator.is_valid(0)


@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_compound_trigger_within_schema_allows_negative_seconds(mode: str):
    trigger = CompoundTrigger.model_validate(
        {
            "triggers": [{"type": "event", "posture": "Reactive"}],
            "require": "all",
            "within": -5,
        }
    )
    assert trigger.within == timedelta(seconds=-5)

    schema = CompoundTrigger.model_json_schema(mode=mode)
    within = schema["$defs"]["CompoundTrigger"]["properties"]["within"]
    assert {"type": "number"} in within["anyOf"]
    assert "minimum" not in within


class TestWorkPoolActionValidation:
    @pytest.mark.parametrize("action_cls", [PauseWorkPool, ResumeWorkPool])
    @pytest.mark.parametrize("kwargs", [{}, {"source": "selected"}])
    def test_selected_requires_work_pool_id(
        self,
        action_cls: type[PauseWorkPool] | type[ResumeWorkPool],
        kwargs: dict[str, Any],
    ):
        with pytest.raises(ValidationError, match="work_pool_id is required"):
            action_cls(**kwargs)

    @pytest.mark.parametrize("action_cls", [PauseWorkPool, ResumeWorkPool])
    def test_inferred_forbids_work_pool_id(
        self, action_cls: type[PauseWorkPool] | type[ResumeWorkPool]
    ):
        with pytest.raises(ValidationError, match="work_pool_id is not allowed"):
            action_cls(source="inferred", work_pool_id=uuid.uuid4())

    @pytest.mark.parametrize("action_cls", [PauseWorkPool, ResumeWorkPool])
    def test_valid_source_and_work_pool_id_combinations(
        self, action_cls: type[PauseWorkPool] | type[ResumeWorkPool]
    ):
        work_pool_id = uuid.uuid4()
        selected = action_cls(source="selected", work_pool_id=work_pool_id)
        assert selected.source == "selected"
        assert selected.work_pool_id == work_pool_id

        inferred = action_cls(source="inferred")
        assert inferred.source == "inferred"
        assert inferred.work_pool_id is None

    @pytest.mark.parametrize("action_type", ["pause-work-pool", "resume-work-pool"])
    @pytest.mark.parametrize(
        ("action_fields", "expected_error"),
        [
            ({}, "work_pool_id is required"),
            ({"source": "selected"}, "work_pool_id is required"),
            (
                {"source": "inferred", "work_pool_id": str(uuid.uuid4())},
                "work_pool_id is not allowed",
            ),
        ],
    )
    def test_automation_core_rejects_invalid_work_pool_action_dict(
        self,
        action_type: str,
        action_fields: dict[str, Any],
        expected_error: str,
    ):
        with pytest.raises(ValidationError, match=expected_error):
            AutomationCore.model_validate(
                {
                    "name": "Invalid work pool action",
                    "trigger": {"type": "event", "posture": "Reactive"},
                    "actions": [{"type": action_type, **action_fields}],
                }
            )


@pytest.mark.parametrize("trigger_cls", [CompoundTrigger, SequenceTrigger])
def test_composite_trigger_for_each_defaults_empty_and_round_trips(
    trigger_cls: type[CompoundTrigger] | type[SequenceTrigger],
):
    base_data: dict[str, Any] = {
        "triggers": [{"type": "event", "posture": "Reactive"}],
    }
    if trigger_cls is CompoundTrigger:
        base_data["require"] = "all"

    default_trigger = trigger_cls.model_validate(base_data)
    assert default_trigger.for_each == set()

    grouped_trigger = trigger_cls.model_validate(
        {
            **base_data,
            "for_each": ["task.slot", "related:deployment:prefect.resource.id"],
        }
    )
    assert grouped_trigger.for_each == {
        "task.slot",
        "related:deployment:prefect.resource.id",
    }

    reloaded = trigger_cls.model_validate_json(grouped_trigger.model_dump_json())
    assert reloaded.for_each == grouped_trigger.for_each


def test_deployment_composite_triggers_inherit_for_each():
    compound = DeploymentCompoundTrigger.model_validate(
        {
            "triggers": [{"type": "event", "posture": "Reactive"}],
            "require": "all",
            "for_each": ["task.slot"],
        }
    )
    assert compound.for_each == {"task.slot"}

    sequence = DeploymentSequenceTrigger.model_validate(
        {
            "triggers": [{"type": "event", "posture": "Reactive"}],
            "for_each": ["related:deployment:prefect.resource.id"],
        }
    )
    assert sequence.for_each == {"related:deployment:prefect.resource.id"}
