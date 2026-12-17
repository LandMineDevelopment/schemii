"""A retained model result carries all contributing sources into another chat."""

import json

import pytest

import test_ai_approval_sources as approvals
import test_ai_approval_waits as waits
import test_ai_inventory_conversations as inventory
import test_ai_secondary_conversations as secondary
from schemii.common.ai.pi import PiError, PiReply
from schemii.common.api.errors import ApiProblem
from schemii.common.query_executions.errors import ConsoleServiceError
from schemii.schemoo import ai_tools
from schemii.schemoo.models import ModelUpdate
from test_schemoo_ai_conversations import call

model_chat = waits.model_chat
library = waits.library
source = waits.source
configured = waits.configured
compiled = waits.compiled
ANSWER = "Derived from the retained execution"


@pytest.fixture
def retained(compiled):
    case = compiled
    saved = inventory.decide(case, True)
    assert saved["status"] == "idle"
    key = saved["activity"][-1]["executionId"]
    case.execution = case.services.console.get_owned("alice", key).model_dump(
        by_alias=True
    )
    case.runtime.requests.clear()
    return case


def _consume(case, *replies, operation="get_result_page", peer=False, mode="automatic"):
    execution = case.peer if peer else case.execution
    args = dict(executionId=execution["id"])
    if operation in {"get_result_page", "export_result"}:
        args["resultId"] = execution["results"][0]["id"]
    case.chat = case.service.create(
        "alice",
        dict(
            modelId=case.model.id,
            providerId="openai",
            aiModelId="test-model",
            modes={
                "list_models": "disabled",
                "list_connections": "disabled",
                operation: mode,
            },
        ),
    )
    case.runtime.replies = [call(dict(operation=operation, args=args)), *replies]
    secondary._next_turn(case, case.chat["revision"])
    assert case.other.id not in str(case.runtime.requests[0])
    return case.service.store.get("alice", case.chat["id"])


@pytest.mark.parametrize(
    "operation", ["get_result_page", "get_execution", "get_activity", "export_result"]
)
@pytest.mark.parametrize("change", ["definition", "model", "grant", "none"])
def test_another_chat_inherits_sources_on_delivery_and_replay(
    retained, operation, change
):
    case = retained
    saved = _consume(
        case, PiReply(ANSWER, ()), PiReply("Next", ()), operation=operation
    )
    assert saved["activity"][-1]["status"] == "succeeded"
    assert saved["status"] == "idle"

    def snapshot():
        return case.service.snapshot("alice", case.chat["id"])

    assert snapshot()["messages"][-1]["text"] == ANSWER
    assert ANSWER not in str(saved)
    for private in ("sourceProof", case.other.id, case.source.id):
        assert private not in str(snapshot())
        assert private not in str(case.runtime.requests)
    if operation == "get_result_page":
        page = json.loads(case.runtime.requests[1][-1]["content"][0]["text"])[0]
        assert page["result"]["sampling"]["returnedRows"] == 100
        assert "rows" not in saved["activity"][-1]["page"]
    if change == "definition":
        updated = case.services.models.update(
            "alice",
            case.other.id,
            ModelUpdate(
                expected_revision=case.other.revision,
                name="Revised contributor",
                definition=case.other.definition,
            ),
        )
        assert updated.revision == case.other.revision + 1
    else:
        case.change(change)
    if change != "none":
        with pytest.raises((ConsoleServiceError, ApiProblem)):
            case.services.console.read_owned(
                "alice", case.execution["id"], case.services.connections
            )
        waits._peer_only(case)
    visible = snapshot()
    assert (ANSWER in str(visible)) == (change == "none")
    assert visible["activity"][-1]["status"] == "succeeded"
    prompt = secondary._next_turn(case, saved["revision"])
    if change != "none":
        assert case.execution["id"] not in str(visible)
        assert case.execution["id"] not in str(prompt)
        assert ANSWER not in str(prompt)


@pytest.mark.parametrize("change", ["model", "grant"])
def test_provider_wait_and_progress_recheck_inherited_sources(retained, change):
    case = retained
    checked = []

    def delayed(*args, **kwargs):
        assert kwargs["is_authorized"]()
        kwargs["on_text"](ANSWER)
        case.change(change)
        checked.append(case.service.snapshot("alice", case.chat["id"])["stream"])
        with pytest.raises(PiError) as error:
            kwargs["is_authorized"]()
        assert error.value.code == "permission_changed"
        return PiReply(ANSWER, ())

    saved = _consume(case, delayed)
    assert checked == [""]
    assert saved["status"] == "failed"
    assert ANSWER not in str(case.service.snapshot("alice", case.chat["id"]))


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("change", ["grant", "none"])
def test_later_proposal_requires_all_sources_even_after_restart(
    retained, restart, change
):
    case = retained
    proposal = call(
        dict(operation="create_preview", args=dict(name=ANSWER, explore={"limit": 2}))
    )
    saved = _consume(case, proposal, PiReply("Done", ()))
    assert saved["status"] == "waiting_approval"
    if restart:
        approvals._restart(case)
    case.change(change)
    pending = case.service.snapshot("alice", case.chat["id"])["pending"]
    assert bool(pending["actions"]) == (change == "none")
    decision = inventory.decide(case, True)
    previews = case.services.models.list_previews("alice", case.model.id)
    if change == "none":
        assert decision["status"] == "idle"
        assert [item.name for item in previews] == [ANSWER]
        assert len(case.runtime.requests) == 3
    else:
        assert pending["actions"] == []
        assert decision["status"] == "failed"
        assert not previews
        assert len(case.runtime.requests) == 2


def test_human_read_stays_available_and_private_to_the_owner(retained):
    case = retained
    console = case.services.console
    access = case.services.connections.for_product("schemoo")
    receipt = console.reserve_read_target(
        "alice",
        connection_id=case.model.connection_id,
        database=case.model.database,
        namespace="public",
        console_id="con_" + "a" * 32,
        statements=["SELECT 1"],
        connection_access=access,
    )
    console.run("alice", receipt.id, connection_access=access)
    case.peer = console.get_owned("alice", receipt.id).model_dump(by_alias=True)
    issued = console.read_owned("alice", case.execution["id"], access)
    with pytest.raises(ConsoleServiceError):
        console.read_owned("bob", issued.execution.id, case.services.connections)
    with pytest.raises(ConsoleServiceError):
        console.schemoo_sources("bob", issued.execution.id, issued.binding)
    case.change("grant")
    saved = _consume(case, PiReply(ANSWER, ()), peer=True)
    assert saved["activity"][-1]["status"] == "succeeded"
    assert (
        case.service.snapshot("alice", case.chat["id"])["messages"][-1]["text"]
        == ANSWER
    )


def test_grant_loss_after_sampling_prevents_the_next_provider_call(
    retained, monkeypatch
):
    case = retained
    sample = ai_tools._bounded_page
    sizes = []

    def revoke(*args):
        result = sample(*args)
        sizes.append(len(result["rows"]))
        case.change("grant")
        return result

    monkeypatch.setattr(ai_tools, "_bounded_page", revoke)
    saved = _consume(case, PiReply(ANSWER, ()))
    assert sizes == [100]
    assert len(case.runtime.requests) == 1
    assert saved["status"] == "failed"
    assert "page" not in case.service.snapshot("alice", case.chat["id"])["activity"][-1]


def test_approved_page_survives_the_first_chat_closing_but_not_revision_loss(retained):
    case = retained
    case.service.delete("alice", case.chat["id"])
    saved = _consume(case, PiReply(ANSWER, ()), mode="ask")
    assert saved["status"] == "waiting_approval"
    assert inventory.decide(case, True)["status"] == "idle"
    assert ANSWER in str(case.service.snapshot("alice", case.chat["id"]))
    case.change("model")
    assert ANSWER not in str(case.service.snapshot("alice", case.chat["id"]))
