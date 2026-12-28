"""Disposable topology for the launcher's private multi-server rehearsal."""

import base64
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import sys
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[2]
LANES = ("ordinary", "control", "readiness", "recovery", "migration")
GID = pwd.getpwuid(os.geteuid()).pw_gid
LABEL = "org.schemii.rehearsal"


def publish(target, contents, mode=0o440):
    with target.open("xb") as stream:
        stream.write(contents.encode())
        os.fchown(stream.fileno(), -1, GID)
        os.fchmod(stream.fileno(), mode)


def available_ports(count):
    result = []
    for number in range(8100, 9000):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", number))
            except OSError:
                continue
        result.append(number)
        if len(result) == count:
            return result
    raise SystemExit("Insufficient free isolated ingress ports")


def credentials(state):
    directory = state / "secrets"
    directory.mkdir(mode=0o700)
    for name in (
        "admin_password",
        "author_password",
        "analyst",
        "account_setup_token",
        "opencode_password",
        *("metadata_" + lane for lane in LANES),
    ):
        publish(
            directory / name,
            secrets.token_hex(24),
            0o400 if name == "author_password" else 0o440,
        )
    publish(
        directory / "metadata_encryption_key",
        base64.b64encode(secrets.token_bytes(32)).decode(),
    )


def provision(state, service, budget, *, single=False):
    # Sent directly to psql over stdin. The local superuser has no TCP password.
    if service == "metadata-postgres":
        db, owner = "schemii", "schemii_metadata_migration"
        logins = [
            ("metadata_" + lane, "schemii_metadata_" + lane, budget[lane])
            for lane in LANES
        ]
        if single:
            logins.append(("metadata_single", "schemii_metadata_single", 16))
    elif service == "demo-postgres":
        db, owner, logins = "analytics", "analyst", [("analyst", "analyst", 32)]
    else:
        raise ValueError("Unknown SQL fixture")
    for name, role, capacity in logins:
        value = (state / "secrets" / name).read_text()
        if (
            not re.fullmatch(r"[a-f0-9]{48}", value)
            or type(capacity) is not int
            or capacity < 1
        ):
            raise ValueError("Invalid disposable role configuration")
        print(
            f"CREATE ROLE {role} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE "
            f"NOREPLICATION NOBYPASSRLS CONNECTION LIMIT {capacity} PASSWORD '{value}';"
        )
    print(f"CREATE DATABASE {db} OWNER {owner};")
    for database in ("postgres", "template1", db):
        print(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC;")
    print(
        f"GRANT CONNECT ON DATABASE {db} TO "
        + ", ".join(role for _, role, _ in logins)
        + ";"
    )
    print(f"\\connect {db}")
    print("REVOKE ALL ON SCHEMA public FROM PUBLIC;")
    print(f"GRANT ALL ON SCHEMA public TO {owner};")


def publish_routes(state, routes):
    directory = state / "pi"
    if not directory.exists():
        directory.mkdir()
        os.chown(directory, -1, GID)
        directory.chmod(0o750)
    endpoints = {route: f"http://schemii-pi-{UUID(route).hex}:4097" for route in routes}
    pending = directory / ".routes"
    publish(pending, json.dumps(endpoints))
    pending.replace(directory / "routes.json")


def fleet(apps, runtimes, ports, binding, snapshot, working):
    resource, generation = binding.split(":")
    immutable = [
        {
            "backend": "sqlite",
            "profileVersion": 1,
            "resourceId": snapshot["snapshot_id"],
            "generation": snapshot["generation"],
        },
        {
            "backend": "duckdb",
            "profileVersion": 1,
            "resourceId": resource,
            "generation": int(generation),
        },
    ]
    return {
        "deployment_id": str(uuid4()),
        "epoch": 1,
        "policy_version": "fleet-v1",
        "key_version": "fleet-v1",
        "apps": [
            {
                "service_id": str(uuid4()),
                "route_id": str(uuid4()),
                "roles": ["api", "bulk"] + (["custody"] if i == apps - 1 else []),
                "immutable": immutable if i == apps - 1 else [],
                "store_authority": str(uuid4()) if i == apps - 1 else None,
            }
            for i in range(apps)
        ],
        "pi": [str(uuid4()) for _ in range(runtimes)],
        "origins": [f"https://localhost:{port}" for port in ports],
        "snapshot": {
            "snapshotId": snapshot["snapshot_id"],
            "generation": snapshot["generation"],
        },
        "working": {"writableId": working["writable_id"]},
        "duckdb": immutable[1],
    }


def listener(template):
    marker = "access_log /dev/stdout schemii;"
    if template.count(marker) != 1:
        raise ValueError("Ingress log contract changed")
    return template.replace(
        marker,
        """
    map $http_x_schemii_proof $record_proof {
        default 0;
        "~^[a-f0-9]{32}$" 1;
    }
    log_format proof '$http_x_schemii_proof $upstream_addr $status';
    access_log /proof.log proof if=$record_proof;""",
    ).replace(
        'proxy_set_header Connection "";',
        'proxy_set_header Connection "";\n            proxy_set_header X-Schemii-Proof "";',
    )


def mount(source, destination, writable=False):
    return {
        "type": "bind",
        "source": str(source),
        "target": destination,
        "read_only": not writable,
        "bind": {"create_host_path": False},
    }


def health(*command):
    return {"test": ["CMD", *command], "interval": "2s", "timeout": "3s", "retries": 15}


def cluster(state, data, contract, mounts, ports, *, single=False):
    project = f"schemii-rehearsal-{state.name}"
    labels = {LABEL: state.name}
    names = ("database", "app-ingress", "ai-runtime", "loopback")
    networks = {
        name: {"internal": name != "loopback", "labels": labels} for name in names
    }
    services = {}
    common = {
        "read_only": True,
        "init": True,
        "cap_drop": ["ALL"],
        "restart": "no",
        "security_opt": ["no-new-privileges:true"],
        "tmpfs": ["/tmp:size=64m,mode=1777"],
        "labels": labels,
        "logging": {"driver": "none"},
        "group_add": [str(GID)],
    }
    images = contract["images"]
    database = {
        **common,
        "image": images["postgres"],
        "user": "postgres",
        "networks": ["database"],
        "group_add": [],
        "tmpfs": [*common["tmpfs"], "/var/lib/postgresql/data:size=256m,mode=1777"],
        "entrypoint": ["/bin/sh", "-ec"],
        "healthcheck": health("pg_isready", "-q", "-h", "/tmp", "-U", "postgres"),
    }
    # Without the image entrypoint initdb only admits loopback. Restrict the
    # application logins to this fixture database and its own private bridge.
    metadata_roles = ",".join("schemii_metadata_" + lane for lane in LANES)
    if single:
        metadata_roles += ",schemii_metadata_single"
    for name, db, roles in (
        ("metadata-postgres", "schemii", metadata_roles),
        ("demo-postgres", "analytics", "analyst"),
    ):
        services[name] = {
            **database,
            "command": [
                'initdb -D "$$PGDATA/db" --no-sync --auth-local=peer --auth-host=scram-sha-256 --encoding=UTF8; '
                f"echo 'host {db} {roles} samenet scram-sha-256' >> \"$$PGDATA/db/pg_hba.conf\"; "
                'exec postgres -D "$$PGDATA/db" -h "*" -k /tmp -c shared_buffers=16MB '
                "-c log_statement=none -c log_min_error_statement=panic"
            ],
        }

    def files(*keys):
        return [
            mount(state / "secrets" / name, "/run/secrets/" + name) for name in keys
        ]

    defaults = (
        contract["shared_environment"] | contract["platforms"]["docker"]["environment"]
    )
    defaults.update(
        SCHEMII_DEVELOPER_INSPECTION="0",
        SCHEMII_ALLOWED_TARGET_HOSTS="demo-postgres",
        SCHEMII_METADATA_TARGET_HOST_ALIASES="metadata-postgres",
        SCHEMII_CONFIG_FILE="/etc/schemii/schemii.toml",
        SCHEMII_TRUSTED_ORIGINS=",".join(data["origins"]),
    )

    def python_service(lane, config, keys):
        environment = defaults | {
            "SCHEMII_METADATA_DSN": f"host=metadata-postgres port=5432 dbname=schemii user=schemii_metadata_{lane}",
            "SCHEMII_METADATA_PASSWORD_FILE": f"/run/secrets/metadata_{lane}",
        }
        if "metadata_encryption_key" in keys:
            environment.update(
                SCHEMII_SETUP_TOKEN_FILE="/run/secrets/account_setup_token",
                SCHEMII_METADATA_ENCRYPTION_KEY_FILE="/run/secrets/metadata_encryption_key",
            )
        return {
            **common,
            "image": project + "-application",
            "pull_policy": "never",
            "tmpfs": ["/tmp:size=16m,mode=1777"],
            "environment": environment,
            "networks": ["database"],
            "volumes": [
                mount(state / config, "/run/schemii/fleet.json"),
                mount(state / "schemii.toml", "/etc/schemii/schemii.toml"),
                *files(*keys),
            ],
            "healthcheck": {"disable": True},
        }

    private = ("account_setup_token", "metadata_encryption_key")
    for service, script, lane, keys in (
        (
            "bootstrap",
            "bootstrap",
            "migration",
            (*private, "metadata_migration", "analyst", "admin_password"),
        ),
        ("proof", "observe", "control", ("metadata_control", "metadata_ordinary")),
    ):
        helper = python_service(lane, "fleet.json", keys)
        helper["volumes"].extend(
            mount(state / f"{p}.py", f"/fleet/{p}.py") for p in (script, "report")
        )
        if service == "proof":
            helper["volumes"].append(mount(state / "evidence", "/evidence", True))
        services[service] = helper

    for i, app in enumerate(data["apps"]):
        name = f"app-{i}"
        config = {
            key: data[key]
            for key in ("deployment_id", "epoch", "policy_version", "key_version")
        }
        publish(state / name, json.dumps(config | app))
        keys = (
            *private,
            "opencode_password",
            *("metadata_" + lane for lane in LANES if lane != "migration"),
        )
        service = python_service("ordinary", name, keys)
        alias = "schemii-route-" + UUID(app["route_id"]).hex
        service["networks"] = {
            "database": {},
            "ai-runtime": {},
            "app-ingress": {"aliases": ["schemii", alias]},
        }
        service["volumes"].append(mount(state / "pi", "/run/schemii/pi"))
        service["environment"].update(
            SCHEMII_PRIVATE_REHEARSAL="1",
            SCHEMII_FLEET_CONFIG="/run/schemii/fleet.json",
            SCHEMII_PI_DIRECTORY="/run/schemii/pi",
        )
        service["healthcheck"] = health(
            "python",
            "-c",
            "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/readiness', timeout=2).read()",
        )
        if app["store_authority"]:
            service["environment"].update(
                SCHEMII_SQLITE_SNAPSHOT_ROOT="/run/schemii/snapshots",
                SQLITE_TMPDIR="/tmp",
                SCHEMII_SQLITE_WRITABLE_ROOT="/run/schemii/writable",
                SCHEMII_SQLITE_WRITABLE_PIN=mounts["pin"],
                SCHEMII_DUCKDB_BINDING=mounts["binding"],
            )
            service["volumes"].extend(
                [
                    mount(mounts["snapshots"], "/run/schemii/snapshots"),
                    mount(mounts["writable"], "/run/schemii/writable", True),
                    mount(state / "managed", "/run/schemii/managed"),
                ]
            )
        services[name] = service

    for i, route in enumerate(data["pi"]):
        services[f"pi-{i}"] = {
            **common,
            "image": project + "-runtime",
            "pull_policy": "never",
            "command": ["node", "server.js"],
            "networks": {"ai-runtime": {"aliases": ["schemii-pi-" + UUID(route).hex]}},
            "environment": {
                "FLEET_EXPECTED_PROTOCOL": str(contract["pi_pool"]["protocol"]),
                "SCHEMII_PI_ROUTE_ID": route,
                "SCHEMII_PI_PASSWORD_FILE": "/run/secrets/opencode_password",
            },
            "volumes": [
                *files("opencode_password"),
                mount(state / "runtime.mjs", "/fleet/runtime.mjs"),
            ],
            "healthcheck": health("node", "/fleet/runtime.mjs"),
        }

    for i, port in enumerate(ports):
        proof = state / "evidence" / f"ingress-{i}.log"
        publish(proof, "", 0o660)
        services[f"ingress-{i}"] = {
            **common,
            "image": images["ingress"],
            "user": "101:101",
            "ports": [f"127.0.0.1:{port}:8443"],
            "networks": {
                "app-ingress": {"aliases": ["schemii-ingress"]},
                "loopback": {},
            },
            "entrypoint": ["/bin/sh", "-ec"],
            "command": [
                f"printf '%s\\n' 'https://localhost:{port} localhost:{port};' > /tmp/authorities.conf; exec nginx -g 'daemon off;'"
            ],
            "volumes": [
                mount(state / "nginx.conf", "/etc/nginx/nginx.conf"),
                mount(state / "localhost.crt", "/etc/nginx/tls/localhost.crt"),
                mount(state / "localhost.key", "/etc/nginx/tls/localhost.key"),
                mount(proof, "/proof.log", True),
            ],
        }
    return {"services": services, "networks": networks}


def main():
    action, folder, *args = sys.argv[1:]
    state = Path(folder)
    contract = json.loads((ROOT / "dev/runtime-contract.json").read_text())
    if action in {"roles", "operator-roles"}:
        provision(
            state,
            *args,
            contract["platforms"]["docker"]["metadata_role_budget"],
            single=action == "operator-roles",
        )
        return
    if action in {"churn", "restored"}:
        routes = json.loads((state / "fleet.json").read_text())["pi"]
        publish_routes(state, routes[1:] if action == "churn" else routes)
        return
    if action not in {"create", "operator-create"}:
        raise ValueError("Unknown rehearsal step")
    apps, runtimes, ingress = map(int, args[:3])
    ports = available_ports(ingress)
    mounts = {
        "binding": args[3],
        "pin": os.environ["SCHEMII_SQLITE_WRITABLE_PIN"],
        "snapshots": Path(os.environ["SCHEMII_SNAPSHOT_DIRECTORY"]),
        "writable": Path(os.environ["SCHEMII_WRITABLE_DIRECTORY"]),
    }
    (snapshot,) = json.loads((mounts["snapshots"] / "manifest.json").read_text())[
        "snapshots"
    ]
    (working,) = json.loads((mounts["writable"] / "manifest.json").read_text())[
        "databases"
    ]
    data = fleet(apps, runtimes, ports, mounts["binding"], snapshot, working)
    credentials(state)
    publish_routes(state, data["pi"])
    publish(state / "fleet.json", json.dumps(data))
    for source in ("observe.py", "bootstrap.py", "report.py", "runtime.mjs"):
        publish(state / source, (Path(__file__).parent / source).read_text())
    publish(state / "schemii.toml", (ROOT / "dev/schemii.toml").read_text())
    publish(
        state / "nginx.conf", listener((ROOT / "dev/ingress/nginx.conf").read_text())
    )
    evidence = state / "evidence"
    evidence.mkdir()
    os.chown(evidence, -1, GID)
    evidence.chmod(0o3770)
    config = json.dumps(
        cluster(state, data, contract, mounts, ports, single=action == "operator-create")
    )
    publish(state / "compose.json", config, 0o400)


if __name__ == "__main__":
    main()
