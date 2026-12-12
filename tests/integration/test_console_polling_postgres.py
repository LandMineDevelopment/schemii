"""Concurrency and retention checks against the real job and console tables."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.postgres.console.execution import ConsoleQueryResult
from schemii.common.postgres.console.models import ConsoleResultColumn
from schemii.schemii.bulk_jobs.repository import JobRepository
from schemii.schemii.console.repository import (
    ConsoleNotFoundError,
    ConsoleTarget,
    PostgresConsoleRepository,
)


@pytest.fixture
def workspace(postgres_metadata):
    owner = postgres_metadata.owner_id
    identifier = "ws_" + uuid4().hex
    with postgres_metadata.connection_factory() as connection:
        connection.execute(
            "INSERT INTO metadata.users(id, display_name) VALUES (%s, 'Viewer')",
            (owner,),
        )
        connection.execute(
            "INSERT INTO schemii.workspaces(id, owner_id, name) VALUES (%s, %s, 'Polling')",
            (identifier, owner),
        )
    return owner, identifier


def test_bulk_poll_observes_committed_revision_during_change(
    postgres_metadata, workspace
):
    factory = postgres_metadata.connection_factory
    owner, identifier = workspace
    key = (owner, identifier, "bjob_" + uuid4().hex)
    jobs = JobRepository(factory)
    original = jobs.create(
        dict(
            ownerId=owner,
            workspaceId=identifier,
            id=key[2],
            status="running",
            revision=1,
            batches=[{"sql": "SELECT 1"}],
        )
    )

    def read_only():
        connection = factory()
        connection.execute("SET TRANSACTION READ ONLY")
        return connection

    polls = JobRepository(read_only)
    with factory() as writer:
        writer.execute(
            """UPDATE schemii.bulk_jobs SET document = document || '{"revision":2,"status":"paused"}'
               WHERE id = %s""",
            (key[2],),
        )
        assert polls.get(*key) == polls.get(*key) == original
    assert polls.get(*key) == dict(original, revision=2, status="paused")
    with pytest.raises(ApiProblem, match="changed"):
        jobs.change(*key, lambda value: value.update(status="queued"), revision=1)
    for wrong in [("other", identifier), (owner, "other")]:
        with pytest.raises(ApiProblem, match="not found"):
            polls.get(*wrong, key[2])


def test_script_history_and_receipt_keep_order_without_reloading_sql(
    postgres_metadata, workspace
):
    owner, identifier = workspace
    profile = postgres_metadata.repositories.connections.create(
        owner,
        PostgresConnectionCreate(
            name="Polling",
            host="application-postgres",
            database="application_data",
            username="reader",
            password="fixture-only-password",
        ),
    )
    repository = PostgresConsoleRepository(postgres_metadata.connection_factory)
    now = datetime.now(timezone.utc)
    sql = ("SELECT 1", "SELECT 2", "SELECT 3")
    repository.record_history(*workspace, "SELECT 0", now, 2)
    repository.record_history(*workspace, sql, now, 2)
    assert [item.sql for item in repository.list_history(*workspace, 10)] == [
        "SELECT 3",
        "SELECT 2",
    ]

    target = ConsoleTarget(profile.id, profile.revision, profile.database, "public")
    record = repository.reserve(
        *workspace, "con_" + uuid4().hex, 1, target, sql, 2, now
    )
    key = (owner, record.execution.id)
    assert repository.get_receipt(*key).execution == record.execution
    assert repository.claim(*key, now).statements == sql
    results = tuple(
        ConsoleQueryResult(
            statement_index=index,
            command="SELECT",
            truncated=False,
            columns=(ConsoleResultColumn(name="value", data_type="integer"),),
            rows=(),
            row_count=count,
            replayable=count is None,
        )
        for index, count in enumerate((0, 3, None))
    )
    completed = repository.succeed(*key, results, now + timedelta(minutes=1), now)
    receipt = repository.get_receipt(*key)
    assert receipt.execution == completed.execution
    assert receipt.target == target and not receipt.statements
    assert [result.has_more for result in receipt.execution.results] == [
        False,
        True,
        True,
    ]
    with pytest.raises(ConsoleNotFoundError):
        repository.get_receipt("other", key[1])
