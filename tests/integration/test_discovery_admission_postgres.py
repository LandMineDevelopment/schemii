"""Single-slot metadata remains available during bounded target admission."""

import pytest
from tests.integration.test_ai_migration_sources_postgres import writer_with_peer
from tests.test_ai_discovery_sources import proposal
from tests.test_discovery_admission import (
    ProbeDriver,
    probe_request,
    waiting_for_permit,
)

from schemii.common.api.errors import ApiProblem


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
