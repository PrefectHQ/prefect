"""
Schemas for sorting Prefect REST API objects.
"""

from collections.abc import Iterable
from typing import Any

import sqlalchemy as sa

from prefect.utilities.collections import AutoEnum

# TODO: Consider moving the `as_sql_sort` functions out of here since they are a
#       database model level function and do not properly separate concerns when
#       present in the schemas module


def _nulls_last(
    column: sa.ColumnElement[Any], descending: bool = False
) -> tuple[sa.ColumnElement[bool], sa.ColumnElement[Any]]:
    """Order NULL values last on both PostgreSQL and SQLite 3.25+."""
    ordered = column.desc() if descending else column.asc()
    return (column.is_(None), ordered)


class FlowRunSort(AutoEnum):
    """Defines flow run sorting options."""

    ID_DESC = AutoEnum.auto()
    START_TIME_ASC = AutoEnum.auto()
    START_TIME_DESC = AutoEnum.auto()
    EXPECTED_START_TIME_ASC = AutoEnum.auto()
    EXPECTED_START_TIME_DESC = AutoEnum.auto()
    NAME_ASC = AutoEnum.auto()
    NAME_DESC = AutoEnum.auto()
    NEXT_SCHEDULED_START_TIME_ASC = AutoEnum.auto()
    END_TIME_DESC = AutoEnum.auto()

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort flow runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "ID_DESC": [db.FlowRun.id.desc()],
            "START_TIME_ASC": [
                *_nulls_last(
                    sa.func.coalesce(
                        db.FlowRun.start_time, db.FlowRun.expected_start_time
                    )
                ),
                db.FlowRun.id.desc(),
            ],
            "START_TIME_DESC": [
                *_nulls_last(
                    sa.func.coalesce(
                        db.FlowRun.start_time, db.FlowRun.expected_start_time
                    ),
                    descending=True,
                ),
                db.FlowRun.id.desc(),
            ],
            "EXPECTED_START_TIME_ASC": [
                *_nulls_last(db.FlowRun.expected_start_time),
                db.FlowRun.id.desc(),
            ],
            "EXPECTED_START_TIME_DESC": [
                *_nulls_last(db.FlowRun.expected_start_time, descending=True),
                db.FlowRun.id.desc(),
            ],
            "NAME_ASC": [db.FlowRun.name.asc(), db.FlowRun.id.desc()],
            "NAME_DESC": [db.FlowRun.name.desc(), db.FlowRun.id.desc()],
            "NEXT_SCHEDULED_START_TIME_ASC": [
                *_nulls_last(db.FlowRun.next_scheduled_start_time),
                db.FlowRun.id.desc(),
            ],
            "END_TIME_DESC": [
                *_nulls_last(db.FlowRun.end_time, descending=True),
                db.FlowRun.id.desc(),
            ],
        }
        return sort_mapping[self.value]


class TaskRunSort(AutoEnum):
    """Defines task run sorting options."""

    ID_DESC = AutoEnum.auto()
    EXPECTED_START_TIME_ASC = AutoEnum.auto()
    EXPECTED_START_TIME_DESC = AutoEnum.auto()
    NAME_ASC = AutoEnum.auto()
    NAME_DESC = AutoEnum.auto()
    NEXT_SCHEDULED_START_TIME_ASC = AutoEnum.auto()
    END_TIME_DESC = AutoEnum.auto()
    DURATION_DESC = AutoEnum.auto()
    DURATION_ASC = AutoEnum.auto()

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort task runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "ID_DESC": [db.TaskRun.id.desc()],
            "EXPECTED_START_TIME_ASC": [
                *_nulls_last(db.TaskRun.expected_start_time),
                db.TaskRun.id.desc(),
            ],
            "EXPECTED_START_TIME_DESC": [
                *_nulls_last(db.TaskRun.expected_start_time, descending=True),
                db.TaskRun.id.desc(),
            ],
            "NAME_ASC": [db.TaskRun.name.asc(), db.TaskRun.id.desc()],
            "NAME_DESC": [db.TaskRun.name.desc(), db.TaskRun.id.desc()],
            "NEXT_SCHEDULED_START_TIME_ASC": [
                *_nulls_last(db.TaskRun.next_scheduled_start_time),
                db.TaskRun.id.desc(),
            ],
            "END_TIME_DESC": [
                *_nulls_last(db.TaskRun.end_time, descending=True),
                db.TaskRun.id.desc(),
            ],
            # break ties (e.g. task runs that haven't started yet) so that
            # paginated results are stable
            "DURATION_DESC": [
                db.TaskRun.estimated_run_time.desc(),
                *_nulls_last(db.TaskRun.expected_start_time, descending=True),
                db.TaskRun.id.desc(),
            ],
            "DURATION_ASC": [
                db.TaskRun.estimated_run_time.asc(),
                *_nulls_last(db.TaskRun.expected_start_time, descending=True),
                db.TaskRun.id.desc(),
            ],
        }
        return sort_mapping[self.value]


class LogSort(AutoEnum):
    """Defines log sorting options."""

    TIMESTAMP_ASC = AutoEnum.auto()
    TIMESTAMP_DESC = AutoEnum.auto()

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return sort keys for a consistent order across log pages."""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "TIMESTAMP_ASC": [
                db.Log.timestamp.asc(),
                db.Log.created.asc(),
                db.Log.id.asc(),
            ],
            "TIMESTAMP_DESC": [
                db.Log.timestamp.desc(),
                db.Log.created.desc(),
                db.Log.id.desc(),
            ],
        }
        return sort_mapping[self.value]


class FlowSort(AutoEnum):
    """Defines flow sorting options."""

    ID_DESC = AutoEnum.auto()
    CREATED_DESC = AutoEnum.auto()
    UPDATED_DESC = AutoEnum.auto()
    NAME_ASC = AutoEnum.auto()
    NAME_DESC = AutoEnum.auto()

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort task runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "ID_DESC": [db.Flow.id.desc()],
            "CREATED_DESC": [db.Flow.created.desc(), db.Flow.id.desc()],
            "UPDATED_DESC": [db.Flow.updated.desc(), db.Flow.id.desc()],
            "NAME_ASC": [db.Flow.name.asc(), db.Flow.id.desc()],
            "NAME_DESC": [db.Flow.name.desc(), db.Flow.id.desc()],
        }
        return sort_mapping[self.value]


class DeploymentSort(AutoEnum):
    """Defines deployment sorting options."""

    ID_DESC = AutoEnum.auto()
    CREATED_DESC = AutoEnum.auto()
    UPDATED_DESC = AutoEnum.auto()
    NAME_ASC = AutoEnum.auto()
    NAME_DESC = AutoEnum.auto()

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort task runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "ID_DESC": [db.Deployment.id.desc()],
            "CREATED_DESC": [db.Deployment.created.desc(), db.Deployment.id.desc()],
            "UPDATED_DESC": [db.Deployment.updated.desc(), db.Deployment.id.desc()],
            "NAME_ASC": [db.Deployment.name.asc(), db.Deployment.id.desc()],
            "NAME_DESC": [db.Deployment.name.desc(), db.Deployment.id.desc()],
        }
        return sort_mapping[self.value]


class ArtifactSort(AutoEnum):
    """Defines artifact sorting options."""

    CREATED_DESC = AutoEnum.auto()
    UPDATED_DESC = AutoEnum.auto()
    ID_DESC = AutoEnum.auto()
    KEY_DESC = AutoEnum.auto()
    KEY_ASC = AutoEnum.auto()

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort task runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "CREATED_DESC": [db.Artifact.created.desc(), db.Artifact.id.desc()],
            "UPDATED_DESC": [db.Artifact.updated.desc(), db.Artifact.id.desc()],
            "ID_DESC": [db.Artifact.id.desc()],
            "KEY_DESC": [
                *_nulls_last(db.Artifact.key, descending=True),
                db.Artifact.id.desc(),
            ],
            "KEY_ASC": [
                *_nulls_last(db.Artifact.key),
                db.Artifact.id.desc(),
            ],
        }
        return sort_mapping[self.value]


class ArtifactCollectionSort(AutoEnum):
    """Defines artifact collection sorting options."""

    CREATED_DESC = AutoEnum.auto()
    UPDATED_DESC = AutoEnum.auto()
    ID_DESC = AutoEnum.auto()
    KEY_DESC = AutoEnum.auto()
    KEY_ASC = AutoEnum.auto()

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort task runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "CREATED_DESC": [
                db.ArtifactCollection.created.desc(),
                db.ArtifactCollection.id.desc(),
            ],
            "UPDATED_DESC": [
                db.ArtifactCollection.updated.desc(),
                db.ArtifactCollection.id.desc(),
            ],
            "ID_DESC": [db.ArtifactCollection.id.desc()],
            "KEY_DESC": [
                db.ArtifactCollection.key.desc(),
                db.ArtifactCollection.id.desc(),
            ],
            "KEY_ASC": [
                db.ArtifactCollection.key.asc(),
                db.ArtifactCollection.id.desc(),
            ],
        }
        return sort_mapping[self.value]


class VariableSort(AutoEnum):
    """Defines variables sorting options."""

    CREATED_DESC = "CREATED_DESC"
    UPDATED_DESC = "UPDATED_DESC"
    NAME_DESC = "NAME_DESC"
    NAME_ASC = "NAME_ASC"

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort task runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "CREATED_DESC": [db.Variable.created.desc(), db.Variable.id.desc()],
            "UPDATED_DESC": [db.Variable.updated.desc(), db.Variable.id.desc()],
            "NAME_DESC": [db.Variable.name.desc(), db.Variable.id.desc()],
            "NAME_ASC": [db.Variable.name.asc(), db.Variable.id.desc()],
        }
        return sort_mapping[self.value]


class BlockDocumentSort(AutoEnum):
    """Defines block document sorting options."""

    NAME_DESC = "NAME_DESC"
    NAME_ASC = "NAME_ASC"
    BLOCK_TYPE_AND_NAME_ASC = "BLOCK_TYPE_AND_NAME_ASC"

    def as_sql_sort(self) -> Iterable[sa.ColumnElement[Any]]:
        """Return an expression used to sort task runs"""
        from prefect.server.database.dependencies import provide_database_interface

        db = provide_database_interface()
        sort_mapping: dict[str, Iterable[sa.ColumnElement[Any]]] = {
            "NAME_DESC": [db.BlockDocument.name.desc(), db.BlockDocument.id.desc()],
            "NAME_ASC": [db.BlockDocument.name.asc(), db.BlockDocument.id.desc()],
            "BLOCK_TYPE_AND_NAME_ASC": [
                *_nulls_last(db.BlockDocument.block_type_name),
                db.BlockDocument.name.asc(),
                db.BlockDocument.id.desc(),
            ],
        }
        return sort_mapping[self.value]
