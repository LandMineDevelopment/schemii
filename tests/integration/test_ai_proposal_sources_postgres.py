"""A server restart must preserve draft provenance without publishing it."""

import json
from types import SimpleNamespace

import pytest

from schemii.common.admin_config import AdminConfig
from schemii.common.ai.targets import fingerprint
from schemii.common.connections.operations import TargetOperation
from schemii.schemii.ai.models import AiCapabilities, SchemiiProposalExecutionCreate
from schemii.schemii.ai.repository import PostgresAiRepository
from schemii.schemii.ai.service import AiService, AiServiceError
from schemii.schemii.ai.source_decision import LiveSource
from tests.integration.test_metadata_target_checks_postgres import _writer
from tests.test_metadata_target_checks import import_workspace


def test_pending_live_draft_after_reopen(postgres_metadata):
    owner = postgres_metadata.owner_id
    with _writer(postgres_metadata, True) as (migration, profile, role, factory):
        workspace = import_workspace(migration, owner, profile)
        access = migration._connections
        services = SimpleNamespace(
            connections=access._connections,
            designs=migration._designs,
            workspaces=migration._workspaces,
            admin_config=AdminConfig(),
        )
        repo = PostgresAiRepository(factory)
        chat = repo.create_chat(
            owner,
            workspace.id,
            "Pending",
            "provider",
            "model",
            AiCapabilities(live_catalog=True, action_modes={"query.draft": "ask"}),
        )
        key = owner, chat.id
        turn, _ = repo.create_turn(*key, "Draft SQL", None, 1000, 2, 100)
        repo.claim_turn(*key, turn.id)
        binding = access.check_operation(owner, profile.id, TargetOperation.AI_READ)
        source = LiveSource(fingerprint(binding))
        service = AiService(repo, None, services)
        drafts = [
            service._save_tool_proposal(
                owner,
                chat,
                turn.id,
                "schemii_open_console",
                {"sql": f"SELECT 'catalog_only_{n}'", "summary": "Review"},
                sources={source},
            )
            for n in range(2)
        ]
        repo.save_continuation(
            *key, turn.id, {"pendingProposalIds": [p.id for p in drafts]}
        )
        repo.pause_turn(*key, turn.id)

        reopened = PostgresAiRepository(factory)
        current = AiService(reopened, None, services)
        approved, pending = reopened.list_proposals(*key)
        for saved, restored in zip(drafts, (approved, pending), strict=True):
            assert (
                saved.source_evidence
                == restored.source_evidence
                == (("live", "", source.digest),)
            )
            assert saved.digest == restored.digest
            payload = restored.model_dump_json() + json.dumps(
                [
                    reopened.proposal_action(*key, saved.id),
                    current._action_context(*key),
                ]
            )
            assert source.digest not in payload and "_sourceEvidence" not in payload
        assert (
            "catalog_only_1"
            in current.visible_history(*key, [pending], ())[0][0].model_dump_json()
        )

        def execute(proposal):
            body = SchemiiProposalExecutionCreate(
                expected_chat_revision=chat.revision,
                expected_proposal_revision=proposal.revision,
                proposal_digest=proposal.digest,
                confirmed=True,
            )
            return current.execute(*key, proposal.id, body)

        receipt = execute(approved)
        assert receipt.status == "succeeded"
        assert reopened.operation_action(*key, receipt.id)[1] == approved.details
        with factory() as db:
            db.execute(
                "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s",
                (role,),
            )
        proposals = reopened.proposals_by_id(*key, {p.id for p in drafts})
        assert len(proposals) == 2
        assert all(
            not p.details for p in current.visible_history(*key, proposals, ())[0]
        )
        with pytest.raises(AiServiceError, match="source changed"):
            execute(pending)
        assert [op.id for op in reopened.list_operations(*key)] == [receipt.id]
        stats = factory.admission_snapshot()
        assert stats.active == stats.rejected == 0 and stats.peak_active == 1
