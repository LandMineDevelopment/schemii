"""An owner reservation never substitutes for the assistant's product grant."""

from __future__ import annotations

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import TargetOperation as Op
from schemii.common.connections.handoff import selected_action
from schemii.common.connections.operations import TargetBinding
from schemii.common.connections.routes import discovery_errors

from .reviews import file_target
from .targets import check_target


def check_delivery(connections, product, owner, scoped, targets):
    """A viewer must retain the original report decision, including its role."""
    for binding in targets:
        if scoped is not None:
            with discovery_errors():
                binding.require_current(scoped.target)
        else:
            check_target(
                connections.for_product(product),
                owner,
                binding.identity.profile_id,
                expected=binding,
            )


def require_source(
    connections, actor, product, chat, targets, *, revision=None, decision=None, operations=()
):
    """Check before queueing, consuming an approval, or executing a tool.

    The body may never substitute a different attachment, model or grant.
    A turn spanning distinct file owners needs a new explicit chat selection.
    Network-only, detached and single-server requests keep their ordinary path.
    """
    if connections.directory is None:
        return
    action = selected_action()
    bindings = [
        t if isinstance(t, TargetBinding) else t.binding
        for t in targets
        if t is not None
    ]
    if action is None and not any(file_target(b) for b in bindings):
        return
    if action and bindings:
        route = action.revisions
        plan = action.plan
        if (
            len(route) >= 2
            and route[0] == chat
            and (revision is None or revision == route[1])
            and (decision is None or route[2:3] == (decision,))
            and Op.AI_READ in plan.requirement.operations
            and all(op in plan.requirement.operations for op in operations)
            and (plan.binding.actor_id, plan.binding.product) == (actor, product)
        ):
            expected = plan.binding.for_operation(Op.AI_READ, plan.grant_revision, None)
            if all(b == expected for b in bindings):
                return
    raise ApiProblem(
        409,
        "ai_source_changed",
        "The selected source has changed. Reopen it before asking the assistant.",
    )
