"""Single-slot metadata remains available during bounded target admission."""

import pytest
from tests.integration.test_ai_migration_sources_postgres import writer_with_peer
from tests.integration.test_metadata_target_checks_postgres import _writer
from tests.test_ai_discovery_sources import proposal
from tests.test_ai_migration_sources import approval_for
from tests.test_discovery_admission import (
    ProbeDriver,
    probe_request,
    waiting_for_permit,
)
from tests.test_metadata_target_checks import import_workspace
from tests.test_migration_drift_resolution import _catalog
from tests.test_target_admission import monitored_read

from schemii.common.api.errors import ApiProblem
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.schemii.console.repository import InMemoryConsoleRepository
from schemii.schemii.console.service import ConsoleService
from schemii.schemii.migrations.service import MigrationServiceError


@pytest.mark.parametrize("assistant", [False, True])
@pytest.mark.parametrize("revoke", [False, True])
def test_no_metadata_lease_across_discovery_wait(
    postgres_metadata, monkeypatch, assistant, revoke
):
    actor = postgres_metadata.owner_id
    with writer_with_peer(postgres_metadata) as (
        service,
        profile,
        secondary,
        grant,
        factory,
    ):
        driver = ProbeDriver(profile.database)
        if assistant:
            probe = proposal(
                service, actor, profile, secondary, "list_namespaces", driver
            )
        else:

            def probe():
                return probe_request(
                    service._connections._connections,
                    driver.gateway,
                    actor,
                    profile,
                    "namespaces",
                )

        with waiting_for_permit(monkeypatch, driver.gateway, probe) as future:
            assert factory.admission_snapshot().active == 0
            if revoke:
                role, _, owner = grant
                with factory() as db:
                    changed = db.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false "
                        "WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                        (role, secondary.id if assistant else profile.id, owner),
                    )
                    assert changed.rowcount == 1

        if revoke:
            with pytest.raises(ApiProblem) as denied:
                future.result()
            assert denied.value.status_code == (409 if assistant else 404)
            driver.assert_released([])
        else:
            result = future.result()
            if assistant:
                assert result.status == "succeeded"
            else:
                assert result.connection_id == profile.id
            driver.assert_released([6])
        assert factory.admission_snapshot().active == 0


@pytest.mark.parametrize("revoke", [True, False])
def test_migration_review_rechecks_contributors_after_login(
    postgres_metadata, monkeypatch, revoke
):
    actor = postgres_metadata.owner_id
    with writer_with_peer(postgres_metadata) as (
        service,
        profile,
        secondary,
        grant,
        factory,
    ):
        workspace = import_workspace(service, actor, profile)
        driver = ProbeDriver(profile.database)
        service._postgres = driver.gateway
        monkeypatch.setattr(
            driver.gateway, "_introspect_connection", lambda *_: _catalog("text")
        )
        approve = approval_for(
            service, actor, workspace.id, secondary, "schemii_review_migration", {}
        )

        def opened():
            assert factory.admission_snapshot().active == 0
            if revoke:
                with factory() as db:
                    changed = db.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false "
                        "WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                        grant,
                    )
                    assert changed.rowcount == 1

        driver.on_open = opened
        if revoke:
            with pytest.raises(MigrationServiceError) as denied:
                approve()
            assert denied.value.code == "connection_changed"
            driver.assert_released([0])
        else:
            assert approve().status == "succeeded"
            driver.assert_released([4])
        snapshot = factory.admission_snapshot()
        assert snapshot.peak_active == 1 and snapshot.active == snapshot.rejected == 0


@pytest.mark.parametrize("revoke", [True, False])
def test_active_monitor_after_login(postgres_metadata, monkeypatch, revoke):
    with _writer(postgres_metadata, managed=True) as (service, profile, role, factory):
        driver = ProbeDriver(profile.database)
        console = ConsoleService(
            repository=InMemoryConsoleRepository(),
            connection_access=service._connections,
            postgres=driver.gateway,
            workspaces=None,
        )

        def opened():
            assert factory.admission_snapshot().active == 0
            if revoke:
                with factory() as db:
                    changed = db.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false "
                        "WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                        (role, profile.id, profile.owner_id),
                    )
                    assert changed.rowcount == 1

        driver.on_open = opened
        with monitored_read(
            monkeypatch, console, driver, postgres_metadata.owner_id, profile
        ) as poll:
            if revoke:
                with pytest.raises(ConsoleServiceError) as denied:
                    poll()
                assert denied.value.code == "console_connection_revoked"
                driver.assert_released([0])
            else:
                assert poll()["databaseState"] == "active"
                driver.assert_released([6])
        snapshot = factory.admission_snapshot()
        assert snapshot.peak_active == 1 and snapshot.active == snapshot.rejected == 0
