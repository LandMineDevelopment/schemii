"""Exercise one continuing HTTPS login and an open PostgreSQL transaction during resize."""

import json
import os
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep

from listener import Client
from report import ADMIN, AUTHOR, check, emit, fleet, run, stage

OPEN = "/schemii/workspaces/postgres"
SELECT = "SELECT id::text AS id FROM public.transfers WHERE id = 1"


def private(path, data):
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as stream:
        json.dump(data, stream)


def provision(client, secrets):
    admin = dict(
        username=ADMIN, password=(secrets / "admin_password").read_text().strip()
    )
    author = dict(
        username=AUTHOR, password=(secrets / "author_password").read_text().strip()
    )
    client.login(admin)
    actor = client.api(
        "POST",
        "/admin/accounts",
        dict(
            **author,
            display_name="Resize author",
            direct_access=dict(capabilities=["schemii:access"]),
        ),
        status=201,
    )["id"]
    client.api("POST", "/auth/logout")
    check(client.login(author) == actor, "author_login")
    profile = client.api(
        "POST",
        "/connections",
        dict(
            name="Transfers",
            host="demo-postgres",
            database="analytics",
            username="analyst",
            sslMode="disable",
            password=(secrets / "analyst").read_text().strip(),
        ),
        status=201,
    )
    workspace = client.api(
        "POST", OPEN, dict(connectionId=profile["id"], namespace="public"), status=201
    )["workspace"]
    check(
        workspace["connectionId"] == profile["id"]
        and workspace["database"] == "analytics",
        "target",
    )
    # The host-only state is never mounted in any app or copied to evidence.
    private(
        secrets / "resize-login",
        dict(
            actor=actor,
            cookie=client.cookie,
            workspace=workspace["id"],
            revision=workspace["revision"],
        ),
    )


def roster(folder, phase, n):
    all_apps = list(range(n))
    active = json.loads((folder / "evidence" / "active").read_bytes())
    peers = json.loads((folder / "peers.json").read_bytes())
    expected = {
        "initial": all_apps[-1:],
        "grown": all_apps[:-2] + all_apps[-1:],
        "hold": all_apps,
        "draining": all_apps[1:],
        "removed": all_apps[1:],
        "replaced": all_apps,
        "final": all_apps[-1:],
    }
    check(n >= 3 and phase in expected and active == expected[phase], "active_roster")
    check(
        sorted(peers.values()) == (all_apps if phase == "draining" else active),
        "private_roster",
    )
    return active, peers


def identify(client, identity, index):
    marker = token_hex(16)
    me = client.api("GET", "/auth/me", listener=index, trace=marker)
    check(
        me["user"]["id"] == identity["actor"]
        and me["capabilities"] == ["schemii:access"]
        and not me["is_admin"],
        "session_continuity",
    )
    return marker


def public(client, identity, active, peers):
    # Observe the normal round-robin order on each independently reloaded
    # listener. No request may select an address or use a routing override.
    for i in reversed(range(len(client.origins))):
        markers = [identify(client, identity, i) for _ in active]
        order = [peers.get(address) for address in client.backends(*markers)]
        check(set(order) == set(active), "auth_roster")
    return order


def sessions(identity):
    return f"/schemii/workspaces/{identity['workspace']}/console/sessions"


def routed(client, identity, peers, session, action, *, execution=None, **options):
    item = identity["workspace"]
    if execution:
        item += ":" + execution
    marker = token_hex(16)
    result = client.routed(
        "retained.session." + action, session, item, trace=marker, **options
    )
    (address,) = client.backends(marker)
    check(peers.get(address) == 0, "wrong_private_peer")
    return result


def open_session(client, identity, peers, order, settings):
    # Continue the observed cycle with the same credentials. Require the actual
    # POST to have reached member zero, regardless of the predicted order.
    for _ in range(order.index(0)):
        identify(client, identity, 0)
    marker = token_hex(16)
    opened = client.api(
        "POST",
        sessions(identity),
        dict(
            consoleId="con_" + token_hex(16),
            expectedWorkspaceRevision=identity["revision"],
            expectedSettingsRevision=settings,
        ),
        status=201,
        trace=marker,
    )
    (address,) = client.backends(marker)
    check(
        peers.get(address) == 0
        and opened["workspaceId"] == identity["workspace"]
        and opened["status"] == "open",
        "wrong_public_owner",
    )
    return opened


def receipt(client, identity, peers, session, execution):
    deadline = monotonic() + 4
    while True:
        result = routed(client, identity, peers, session, "status", execution=execution)
        if result["status"] == "succeeded":
            break
        check(
            result["status"] in ("reserved", "running") and monotonic() < deadline,
            "query_completion",
        )
        sleep(0.04)
    check(
        result["sessionId"] == session
        and result["id"] == execution
        and not result["errorMessage"]
        and len(result["results"]) == 1
        and result["results"][0]["rows"] == [["1"]]
        and not result["results"][0]["truncated"],
        "retained_row",
    )


def close(client, identity, session):
    client.routed("retained.session.close", session, identity["workspace"], status=204)
    check(
        client.api("GET", sessions(identity))["sessionIds"] == [], "close_not_visible"
    )


def main(phase, directory):
    root = Path(directory)
    data = fleet(root / "fleet.json")
    active, peers = roster(root, phase, len(data["apps"]))
    client = Client(root, data["origins"])
    stage("resize-" + phase)
    secrets = root / "secrets"
    login = secrets / "resize-login"
    held = secrets / "resize-hold"
    if phase == "initial":
        provision(client, secrets)
    identity = json.loads(login.read_bytes())
    client.cookie = identity["cookie"]
    settings = client.api("GET", "/schemii/console/settings")["revision"]
    order = public(client, identity, active, peers)
    if phase == "hold":
        opened = open_session(client, identity, peers, order, settings)
        session = opened["id"]
        execution = routed(
            client,
            identity,
            peers,
            session,
            "run",
            status=201,
            data=dict(
                sql=SELECT, commitMode="manual", expectedRevision=opened["revision"]
            ),
        )["id"]
        receipt(client, identity, peers, session, execution)
        private(held, dict(session=session, execution=execution))
        emit(ordinaryOwner=0, retainedRows=1)
    elif phase == "draining":
        lease = json.loads(held.read_bytes())
        session = lease["session"]
        check(
            client.api("GET", sessions(identity))["sessionIds"] == [session],
            "missing_retention",
        )
        status = routed(client, identity, peers, session, "view")
        check(
            status["id"] == session
            and status["status"] == "open"
            and status["transactionStatus"] == "intrans",
            "lost_transaction",
        )
        receipt(client, identity, peers, **lease)
        close(client, identity, session)
        emit(withdrawnOwner=0, retainedRows=1, closed=True)
    elif phase == "replaced":
        old = json.loads(held.read_bytes())["session"]
        fresh = open_session(client, identity, peers, order, settings)["id"]
        check(fresh != old, "reused_session")
        denied = client.api(
            "POST",
            "/common/placements",
            dict(
                purpose="retained.session.view",
                resource=old,
                item=identity["workspace"],
            ),
            status=410,
        )
        check(denied["error"]["code"] == "console_session_gone", "old_handle_not_retired")
        check(
            routed(client, identity, peers, fresh, "view")["id"] == fresh,
            "replacement_lost",
        )
        close(client, identity, fresh)
        emit(replacement=0, staleRefused=True, closed=True)
    elif phase == "final":
        check(
            client.api("GET", sessions(identity))["sessionIds"] == [],
            "orphaned_session",
        )
        client.api("POST", "/auth/logout")
        login.unlink()
        held.unlink()
    emit(
        listeners=len(client.origins),
        publicMembers=len(active),
        sessionContinued=True,
        requests=client.calls,
    )


if __name__ == "__main__":
    run(main)
