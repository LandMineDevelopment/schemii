"""Continue one personal workspace through a reversible operator rollout."""

import json
from pathlib import Path

from listener import Client
from report import check, emit, fleet, run, stage
from resize_proof import provision, public


def main(phase, directory):
    stage("operator-" + phase)
    root = Path(directory)
    data = fleet(root / "fleet.json")
    session = root / "secrets/resize-login"
    single = phase in {"single-in", "single-out"}
    active = json.loads((root / "evidence/active").read_bytes())
    peers = json.loads((root / "peers.json").read_bytes())
    expected = (
        [-1] if single else list(range(int(phase == "cluster-in"), len(data["apps"])))
    )
    check(active == expected and sorted(peers.values()) == active, "profile_roster")
    client = Client(root, data["origins"], placement=not single)
    if phase == "single-in":
        provision(client, root / "secrets")
    identity = json.loads(session.read_bytes())
    client.cookie = identity["cookie"]
    public(client, identity, active, peers)
    outage = phase == "degraded"
    for i in range(len(client.origins)):
        reply = client.api(
            "GET",
            "/ai/prototype/credentials",
            listener=i,
            status=503 if outage else 200,
        )
        if outage:
            check(reply["error"]["code"] == "pi_unavailable", "wrong_degradation")
        else:
            check(reply == {"credentials": []}, "pi_unreachable")
        # Check ordinary, target-backed work even while every cluster Pi
        # endpoint is absent. The user never signs in a second time.
        with client.request(
            "GET", "/schemii/workspaces/" + identity["workspace"], listener=i
        ) as response:
            check(
                response.getheader("X-Schemii-Placement") == (None if single else "1"),
                "wrong_profile",
            )
            workspace = json.loads(response.read(1024**2))
        check(
            workspace["id"] == identity["workspace"]
            and workspace["revision"] == identity["revision"]
            and workspace["database"] == "analytics",
            "workspace_changed",
        )
        profile = workspace["connectionId"]
        result = client.api("GET", f"/connections/{profile}/namespaces", listener=i)
        check(
            result["connectionId"] == profile
            and {"name": "public", "system": False} in result["namespaces"],
            "target_unavailable",
        )
    if phase == "single-out":
        client.api("POST", "/auth/logout")
        session.unlink()
    emit(
        active=len(active),
        listeners=len(client.origins),
        sessionPreserved=True,
        ordinary=True,
        piAvailable=not outage,
    )


if __name__ == "__main__":
    run(main)
