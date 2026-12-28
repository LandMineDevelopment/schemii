"""Resolve existing console handles, never a client-specified path or owner.

The directory only selects a member. The product handler still requires the
current target, original role and session before starting or delivering work.
"""

from __future__ import annotations

import re

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.handoff import Pinned
from schemii.common.metadata.membership import MemberRef, MembershipLost
from schemii.common.metadata.permits import Ticket
from schemii.common.metadata.routing import Selection

# A resource key plus at most two opaque item keys. Never persist a URL, page
# cursor or filter. Item keys always occur as complete path components.
_SESSION = {
    "view": ("GET", ""),
    "close": ("DELETE", ""),
    "run": ("POST", "/executions"),
    "plan": ("POST", "/explain"),
    "status": ("GET", "/executions/{}"),
    "activity": ("GET", "/activity"),
    "stop": ("POST", "/cancel"),
    "upload": ("POST", "/copy/uploads"),
    "put": ("PUT", "/copy/uploads/{}"),
    "download": ("POST", "/copy/downloads"),
    "stream": ("POST", "/copy/download"),
    "save": ("GET", "/copy/downloads/{}"),
    "receipt": ("GET", "/copy/downloads/{}/status"),
}
_READ = {
    "run": ("POST", "/run"),
    "page": ("GET", ""),
    "export": ("GET", "/export.csv"),
    "close": ("DELETE", ""),
}
_TRANSACTION = {
    "run": ("POST", "/executions"),
    "commit": ("POST", "/commit"),
    "rollback": ("POST", "/rollback"),
}
_RESULT = {
    "view": ("GET", ""),
    "activity": ("GET", "/activity"),
    "page": ("GET", "/results/{}"),
    "export": ("GET", "/results/{}/export.csv"),
}
_PATHS = {
    "session": (_SESSION, "/schemii/workspaces/{}/console/sessions/"),
    "transaction": (_TRANSACTION, "/schemii/workspaces/{}/console/transactions/"),
    "read": (_READ, "/schemii/snapshot-workspaces/{}/reads/"),
    "execution": (_RESULT, "/schemii/workspaces/{}/console/executions/"),
    "common": (_RESULT, "/common/query-executions/"),
}


def destination(intent):
    purpose, _, name = intent.purpose.partition(".")
    kind, _, action = name.partition(".")
    if purpose != "retained" or kind not in _PATHS:
        raise PermissionError
    actions, prefix = _PATHS[kind]
    if action not in actions or (action == "activity" and kind == "execution"):
        raise PermissionError
    method, suffix = actions[action]
    ids = intent.item.split(":") if intent.item else []
    if not all(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", part) for part in [intent.resource, *ids]
    ):
        raise PermissionError
    if len(ids) != prefix.count("{}") + suffix.count("{}"):
        raise PermissionError
    workspace = ids.pop(0) if kind != "common" else None
    if kind == "session" and action in {"put", "save", "receipt"}:
        if not re.fullmatch(r"cpy_[a-f0-9]{32}", ids[0]):
            raise PermissionError
    path = prefix.format(workspace) + intent.resource + suffix.format(*ids)
    return kind, workspace, "/api/v1" + path, method


def retained(sources, cursor, actor, intent):
    kind, workspace, path, method = destination(intent)
    if (
        workspace
        and sources._auth.capability_revision(actor, ("schemii:access",), cursor=cursor)
        is None
    ):
        raise PermissionError
    key = intent.resource
    receipt = None
    if kind in ("common", "execution"):
        # Every result belongs to one execution incarnation, including model
        # previews without a workspace. A permit generation is a separate ID.
        cursor.execute(
            """
            SELECT d.deployment_id,m.epoch,m.route_id,m.incarnation,m.state,e.workspace_id,
                   e.generation,e.generation AS operation,NULL AS lane,
                   1 AS binding_revision,0 AS grant_revision
            FROM schemii.console_executions e
            JOIN metadata.app_members m ON e.runtime_id=m.incarnation
            JOIN metadata.deployment d ON d.epoch=m.epoch
            WHERE e.id=%s AND e.owner_id=%s AND NOT e.report_only AND e.owner_lost_at IS NULL
            FOR SHARE OF e,m
        """,
            (key, actor),
        )
        receipt = cursor.fetchone()
        if not receipt or (kind == "execution" and receipt["workspace_id"] != workspace):
            raise MembershipLost("Result owner changed")
        workspace = receipt["workspace_id"]
        kind = "result"
    if kind == "transaction":
        cursor.execute(
            """
            SELECT runtime_id FROM schemii.console_transactions
            WHERE id=%s AND owner_id=%s AND workspace_id=%s AND status IN ('open','failed')
            FOR SHARE
        """,
            (key, actor, workspace),
        )
        transaction = cursor.fetchone()
        if not transaction:
            raise PermissionError
        key = workspace
    cursor.execute(
        """
        SELECT g.*,h.grant_revision,h.binding_revision
        FROM metadata.retained_handles h JOIN metadata.permit_grants g USING (generation)
        WHERE h.actor=%s AND h.kind=%s AND h.resource_id=%s
          AND h.workspace_id IS NOT DISTINCT FROM %s
          AND g.lane='retained' FOR SHARE OF h,g
    """,
        (actor, kind, key, workspace),
    )
    row = cursor.fetchone()
    if not row and intent.purpose in ("retained.session.view", "retained.session.close"):
        raise ApiProblem(410, "console_session_gone", "This session is no longer registered.")
    # Loss of contact does not prove termination. Blocked handles stay fenced.
    if row and row["blocked"]:
        row = None
    if (
        row
        and kind == "transaction"
        and row["incarnation"] != transaction["runtime_id"]
    ):
        raise MembershipLost("Transaction owner changed")
    if receipt:
        if row and row["incarnation"] != receipt["incarnation"]:
            raise MembershipLost("Result owner changed")
        # Poll queued and terminal receipts even without a live cursor.
        # A draining owner must still show the exact existing permit.
        polling = intent.purpose.endswith((".view", ".activity"))
        if not row or (polling and receipt["state"] != "draining"):
            row = receipt
    if not row:
        raise MembershipLost("Reconnect to the original resource")
    member = MemberRef(
        row["deployment_id"], row["epoch"], row["route_id"], row["incarnation"]
    )
    ticket = Ticket(member, row["operation"], row["generation"])
    return Pinned(
        path,
        method,
        Selection(
            actor,
            ticket,
            1,
            row["grant_revision"],
            row["binding_revision"],
            row["lane"],
        ),
    )
