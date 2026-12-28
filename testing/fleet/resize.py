"""Roster publication and listener proofs in the private resize rehearsal only."""

import json
import os
from pathlib import Path
import re
from secrets import token_hex
import sys
from time import monotonic, sleep
from uuid import UUID

if __name__ == "__main__":  # -I excludes the launch directory and user site.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from listener import Client
from plan import GID, mount, publish
from report import check, emit, fleet, run, stage


def replace(path, contents, mode=0o440):
    pending = path.with_suffix(".pending")
    publish(pending, contents, mode)
    pending.replace(path)


def member_index(name):
    return -1 if name == "app-single" else int(name[4:])


def indexes(data, names):
    if "single_route" in data and list(names) == ["app-single"]:
        return [-1]
    allowed = {f"app-{i}": i for i in range(len(data["apps"]))}
    check(
        names and set(names) <= allowed.keys() and len(names) == len(set(names)),
        "unexpected_members",
    )
    return sorted(allowed[name] for name in names)


def upstream(data, active, generation, *, starting=False):
    # Only the initial listener starts before its app. Subsequent reloads must
    # resolve every exact private alias during configuration validation.
    lines = [
        f'map $http_x_schemii_proof $fleet_revision {{ default "{generation}"; }}',
        "upstream schemii_backend {",
        f"    zone schemii_wave_{generation} {max(64, 8 * len(active))}k;",
    ]
    for i in active:
        route = UUID(
            data["single_route"] if i == -1 else data["apps"][i]["route_id"]
        ).hex
        suffix = " resolve" if starting else ""
        lines.append(f"    server schemii-route-{route}:8000{suffix};")
    return "\n".join([*lines, "}", ""])


def resize_listener(template):
    original = """    upstream schemii_backend {
        zone schemii_backend 64k;
        server schemii:8000 resolve;
    }"""
    check(template.count(original) == 1, "upstream_contract")
    return template.replace(
        original,
        """    include /run/schemii/backends/active.conf;
    log_format roster '$http_x_schemii_proof $fleet_revision $upstream_addr $status';
    access_log /roster.log roster if=$record_proof;""",
    )


def configure(root, data, spec):
    endpoints = root / "backends"
    endpoints.mkdir()
    os.chown(endpoints, -1, GID)
    endpoints.chmod(0o750)
    first = [len(data["apps"]) - 1]
    publish(
        endpoints / "active.conf", upstream(data, first, token_hex(16), starting=True)
    )
    nginx = root / "nginx.conf"
    replace(nginx, resize_listener(nginx.read_text()))
    services = spec["services"]
    for i in range(len(data["origins"])):
        proof = root / "evidence" / f"roster-{i}.log"
        publish(proof, "", 0o660)
        services[f"ingress-{i}"]["volumes"].extend(
            [
                mount(endpoints, "/run/schemii/backends"),
                mount(proof, "/roster.log", True),
            ]
        )

    # Reuse only the fresh migration role. No target or user secret in this helper.
    script = root / "upgrade.py"
    publish(script, Path(__file__).with_name("upgrade.py").read_text())
    bootstrap = services["bootstrap"]
    services["upgrade"] = {
        **bootstrap,
        "environment": {
            name: bootstrap["environment"][name]
            for name in ("SCHEMII_METADATA_DSN", "SCHEMII_METADATA_PASSWORD_FILE")
        },
        "volumes": [
            mount(
                root / "secrets/metadata_migration", "/run/secrets/metadata_migration"
            ),
            mount(root / "fleet.json", "/run/schemii/fleet.json"),
            mount(root / "report.py", "/fleet/report.py"),
            mount(script, "/fleet/upgrade.py"),
            mount(root / "evidence", "/evidence", True),
        ],
    }


def addresses(rows, root, expected, images):
    peers = {}
    for row in rows:
        label, service, image, ip = row.split()
        check(label == root.name and service in expected, "unexpected_service")
        check(image == images[service], "image_revision")
        check(re.fullmatch(r"[0-9.]+", ip), "no_private_address")
        check(ip + ":8000" not in peers, "duplicate_peer")
        peers[ip + ":8000"] = member_index(service)
    check(
        sorted(peers.values()) == sorted(map(member_index, expected)),
        "missing_peer",
    )
    return peers


def observation(log, marker):
    deadline = monotonic() + 1.5
    while True:
        matching = [
            line.split()
            for line in log.read_text().splitlines()
            if line.startswith(marker + " ")
        ]
        if matching:
            check(
                len(matching) == 1 and len(matching[0]) == 4, "ambiguous_roster_trace"
            )
            _, revision, address, status = matching[0]
            return revision, address, status
        check(monotonic() < deadline, "missing_roster_trace")
        sleep(0.02)


def confirm(root, data, active, generation, *, paused=False):
    path = root / "backends/active.conf"
    check(path.read_text() == upstream(data, active, generation), "unexpected_roster")
    peers = json.loads((root / "peers.json").read_bytes())
    client = Client(root, data["origins"])
    for i in range(len(client.origins)):
        deadline = monotonic() + 8
        selected = set()
        while len(selected) < len(active):
            check(monotonic() < deadline, "roster_not_served")
            marker = token_hex(16)
            response = client.api(
                "GET",
                "/readiness",
                listener=i,
                trace=marker,
                status=(200, 503) if "single_route" in data else 200,
            )
            revision, address, status = observation(
                root / "evidence" / f"roster-{i}.log", marker
            )
            if revision != generation:
                # A graceful reload is asynchronous. A previous worker cannot
                # acknowledge the new selection, even for a surviving peer.
                sleep(0.04)
                continue
            if paused:
                check(
                    status == "503"
                    and address == "-"
                    and response == {"maintenance": True},
                    "gate_not_closed",
                )
                break
            check(
                status == "200"
                and response["ready"]
                and response["persistence"] == "durable",
                "not_ready",
            )
            check(peers.get(address) in active, "misrouted_request")
            selected.add(peers[address])
    if paused:
        active = []
    replace(root / "evidence/active", json.dumps(active))
    emit(active=len(active), listeners=len(client.origins), checks=client.calls)


def main(action, directory, *args):
    root = Path(directory)
    stage("roster-" + action)
    data = fleet(root / "fleet.json")
    source = root / "compose.json"
    spec = json.loads(source.read_bytes())
    if action == "configure":
        configure(root, data, spec)
        replace(source, json.dumps(spec), 0o400)
    elif action == "swap":
        spec["services"]["app-0"]["image"] = f"schemii-rehearsal-{root.name}-wave"
        replace(source, json.dumps(spec), 0o400)
    elif action == "peers":
        baseline, wave, *names = args
        indexes(data, names)
        check(
            (not wave if "single_route" in data else baseline != wave),
            "identical_images",
        )
        images = {
            name: wave
            if spec["services"][name]["image"].endswith("-wave")
            else baseline
            for name in names
        }
        peers = addresses(sys.stdin, root, names, images)
        replace(root / "peers.json", json.dumps(peers), 0o400)
        emit(running=len(peers), revisions=len(set(images.values())))
    elif action in {"publish", "confirm", "pause", "closed"}:
        generation, *names = args
        check(re.fullmatch(r"[a-f0-9]{32}", generation), "invalid_generation")
        active = indexes(data, names)
        paused = action in {"pause", "closed"}
        check(not paused or "single_route" in data, "operator_only")
        if action in {"publish", "pause"}:
            if "single_route" in data:
                replace(
                    root / "backends/gate.conf",
                    """default_type application/json;
return 503 '{"maintenance":true}';
"""
                    if paused
                    else "",
                )
            replace(root / "backends/active.conf", upstream(data, active, generation))
        else:
            confirm(root, data, active, generation, paused=paused)
    else:
        check(False, "unknown_roster_action")


if __name__ == "__main__":
    run(main)
