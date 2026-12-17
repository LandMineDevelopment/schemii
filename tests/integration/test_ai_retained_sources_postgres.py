"""Retained assistant output and later approvals share one real metadata slot."""

from types import SimpleNamespace

import pytest
from tests.integration.test_ai_migration_sources_postgres import writer_with_peer
from tests.test_ai_retained_sources import (
    chat_for,
    copy_ticket,
    execute,
    page,
    produce,
    raw_http,
    sample,
    save,
    setup_case,
)
from tests.test_console import ConsolePostgresGateway
from tests.test_metadata_target_checks import import_workspace
from tests.test_raw_console import policy_fixture

from schemii.common.admin_config import AdminConfig
from schemii.common.api.errors import ApiProblem
from schemii.schemii.ai.repository import PostgresAiRepository
from schemii.schemii.ai.service import AiService, AiServiceError
from schemii.schemii.console.raw_session import RawSessionService
from schemii.schemii.console.repository import PostgresConsoleRepository
from schemii.schemii.console.service import ConsoleService


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("revoke", [False, True])
def test_authority_after_origin_chat_deletion(postgres_metadata, raw, revoke):
    actor = postgres_metadata.owner_id
    with writer_with_peer(postgres_metadata) as (
        service,
        profile,
        secondary,
        grant,
        factory,
    ):
        workspace = import_workspace(service, actor, profile)
        gateway = ConsolePostgresGateway()
        console = ConsoleService(
            repository=PostgresConsoleRepository(factory),
            connection_access=service._connections,
            postgres=gateway,
            workspaces=service._workspaces,
        )
        services = SimpleNamespace(
            admin_config=AdminConfig(),
            connections=service._connections._connections,
            console=console,
            postgres=gateway,
            workspaces=service._workspaces,
            designs=service._designs,
        )
        ai = AiService(PostgresAiRepository(factory), None, services)
        ai.raw_console = RawSessionService(console, service._connections, gateway)
        _, session = policy_fixture()
        case = setup_case(ai, actor, workspace, secondary, session)
        try:
            result = produce(case, raw=raw)
            if raw:
                chat, turn = chat_for(ai, actor, workspace)
                sources = set()
                assert sample(case, chat, turn, result, sources)["results"]
                saved = save(
                    case,
                    chat,
                    turn,
                    "schemii_read_query",
                    {"queries": [{"label": "Derived", "sql": "SELECT 9"}]},
                    sources,
                )
                # Load the hidden source references back from the persisted review.
                later = PostgresAiRepository(factory).get_proposal(
                    actor, chat.id, saved.id
                )
                assert secondary.id not in later.model_dump_json()
                ticket = copy_ticket(case, "download")
                ai.raw_console.authorize_ticket(ticket)
            else:
                cursor = page(case, result).next_cursor
                assert cursor
            if revoke:
                with factory() as db:
                    db.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                        grant,
                    )
            if raw:
                if revoke:
                    with pytest.raises(ApiProblem):
                        raw_http(case, result)
                    with pytest.raises(AiServiceError):
                        execute(case, chat, later)
                    assert not gateway.executed
                    with pytest.raises(ApiProblem) as blocked:
                        ai.raw_console.authorize_ticket(ticket)
                    assert blocked.value.code == "ai_permission_changed"
                    with factory() as db:
                        db.execute(
                            "UPDATE metadata.auth_role_connections SET allow_authoring=true WHERE role_id=%s AND connection_id=%s AND owner_id=%s",
                            grant,
                        )
                    with pytest.raises(ApiProblem) as expired:
                        raw_http(case, result)
                    assert expired.value.code == "console_execution_not_found"
                    with pytest.raises(ApiProblem):
                        ai.raw_console.authorize_ticket(ticket)
                    assert (
                        ai.raw_console.get(actor, workspace.id, session["id"])
                        is session
                    )
                else:
                    assert raw_http(case, result)["results"]
                    assert execute(case, chat, later).status == "succeeded"
            elif revoke:
                with pytest.raises(ApiProblem) as denied:
                    page(case, result, cursor)
                assert denied.value.code == "console_target_changed"
            else:
                assert len(page(case, result, cursor).rows) == 5
        finally:
            ai.raw_console.close_session(session)
        state = factory.admission_snapshot()
        assert state.peak_active == 1 and state.active == state.rejected == 0
