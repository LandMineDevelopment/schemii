#!/usr/bin/env python3
"""Check the Compose runtime contract without starting services or reading state.

The Compose reader deliberately accepts only the checked-in indented mapping
surface we own. It does not interpolate ambient environment or execute Docker.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]


class ParityError(ValueError):
    """Deployment source differs from the reviewed runtime contract."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ParityError(message)


def sections(text: str) -> dict[str, str]:
    """Read direct service blocks, rejecting duplicate names and unknown syntax."""
    body = text.split("\nservices:\n", 1)[1]
    body = re.split(r"\n(?=[^\s#])", body, maxsplit=1)[0]
    matches = list(re.finditer(r"^  ([\w-]+):\s*$", body, re.M))
    result = {}
    for i, match in enumerate(matches):
        name = match[1]
        require(name not in result, f"duplicate service: {name}")
        result[name] = body[
            match.end() : matches[i + 1].start() if i + 1 < len(matches) else len(body)
        ]
    require(bool(result), "no Compose services discovered")
    return result


def environment(service: str) -> dict[str, str]:
    match = re.search(r"^    environment:\n((?:^      .*\n)+)", service, re.M)
    require(match is not None, "missing Compose environment mapping")
    assert match
    result = {}
    for line in match[1].splitlines():
        entry = re.fullmatch(r"      ([A-Z][A-Z0-9_]*): (.+)", line)
        require(entry is not None, "unsupported Compose environment syntax")
        assert entry
        key, value = entry.groups()
        require(key not in result, f"duplicate environment key: {key}")
        value = value.strip("\"'")
        # Only accept a single default expression, never arbitrary interpolation.
        default = re.fullmatch(r"\$\{" + key + r":-([^{}]+)\}", value)
        result[key] = default[1] if default else value
    return result


def source_module(root: Path, name: str):
    spec = importlib.util.spec_from_file_location(
        "parity_" + name.replace("/", "_"), root / name
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_ingress(service: str, nginx: str, budget: dict) -> None:
    slots = budget["worker_connections"]
    reports = budget["report_requests"]
    nofile = budget["nofile"]
    require(
        0 < reports and 2048 + 2 * reports < slots < nofile,
        "ingress needs room for idle clients, proxy pairs and other descriptors",
    )
    require(
        f"    mem_limit: ${{SCHEMII_INGRESS_MEMORY:-{budget['memory']}}}\n" in service
        and f"    cpus: ${{SCHEMII_INGRESS_CPUS:-{budget['cpus']}}}\n" in service
        and f"    ulimits:\n      nofile:\n        soft: {nofile}\n        hard: {nofile}\n"
        in service,
        "ingress resource budget drift",
    )
    require(
        environment(service).get("SCHEMII_AUTHORITY_MAP")
        == "${SCHEMII_STACK_AUTHORITY_MAP:-}"
        and '"$$SCHEMII_AUTHORITY_MAP" > /tmp/authorities.conf' in service
        and '"Host: localhost:${SCHEMII_TEST_APP_PORT:-8001}"' in service,
        "ingress authority map or readiness Host drift",
    )
    lines = [line.strip() for line in nginx.splitlines()]
    resolution, _, public = nginx.partition("        location / {")
    require(
        "location = /_schemii/resolve {\n            internal;" in resolution
        and all(
            text.count("proxy_set_header Host $public_authority;") == 1
            for text in (resolution, public)
        ),
        "private or public ingress authority drift",
    )
    for directive in (
        "worker_processes 1;",
        f"worker_connections {slots};",
        f"keepalive_timeout {budget['keepalive_timeout']};",
        f"keepalive_requests {budget['keepalive_requests']};",
        "limit_conn_zone $server_port zone=reports:64k;",
        "resolver 127.0.0.11 valid=2s ipv6=off;",
        "resolver_timeout 2s;",
        '"~^/api/v1/common/operations/(?<handoff>[a-f0-9]{32})/dispatch(?:/upload)?$" $handoff;',
        '"~^/api/v1/common/operations/[a-f0-9]{32}/dispatch(?:/upload)?$" dispatch;',
        'location ~ "^/api/v1/common/operations/[a-f0-9]{32}/dispatch(?:/upload)?$" {',
        "location ~ /upload$ {",
        "limit_conn_status 429;",
        "error_page 429 = @report_busy;",
        'map "https://$http_host" $public_authority {',
        "include /tmp/authorities.conf;",
        'if ($public_authority = "") { return 400; }',
        "auth_request /_schemii/resolve;",
        "auth_request_set $owner_route $upstream_http_x_schemii_owner;",
        'proxy_set_header X-Schemii-Reservation "";',
        'proxy_set_header X-Schemii-Owner "";',
        "proxy_set_header X-Schemii-Hop $owner_action;",
        "proxy_set_header X-Schemii-Hop resolve;",
        "proxy_set_header X-Schemii-Reservation $owner_reservation;",
        "proxy_hide_header X-Schemii-Owner;",
        "proxy_pass_request_body off;",
        "proxy_pass_request_headers off;",
        '"~^[a-f0-9]{32}$" "schemii-route-$owner_route:8000";',
        "proxy_set_header X-Forwarded-Host $public_authority;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
        "proxy_set_header X-Forwarded-For $remote_addr;",
        "proxy_next_upstream off;",
        "proxy_buffering off;",
        "proxy_request_buffering off;",
    ):
        require(lines.count(directive) == 1, f"ingress directive drift: {directive}")
    for directive in (
        f"limit_conn reports {reports};",
        "client_max_body_size 0;",
        "proxy_pass http://$owner_backend;",
    ):
        require(lines.count(directive) == 2, f"direct and routed ingress drift: {directive}")


def check(root: Path = ROOT) -> dict:
    contract = json.loads((root / "dev/runtime-contract.json").read_text())
    require(contract["schema"] == 1, "unsupported runtime contract")
    policy = contract["postgresql_policy"]
    require(
        policy
        == {
            "cluster_names": ["metadata", "target"],
            "settings": {
                "fsync": "on",
                "synchronous_commit": "on",
                "full_page_writes": "on",
                "password_encryption": "'scram-sha-256'",
            },
            "application_role_flags": [
                "LOGIN",
                "NOSUPERUSER",
                "NOCREATEDB",
                "NOCREATEROLE",
                "NOINHERIT",
                "NOREPLICATION",
            ],
        },
        "PostgreSQL safety policy drift",
    )
    profile = contract["platforms"]["docker"]
    require(bool(profile["reason"].strip()), "Docker: runtime reason required")
    admission = profile["target_admission"]
    require(
        1 <= admission["maximum_per_identity"] <= admission["maximum_total"],
        "invalid target admission",
    )
    metadata = int(
        contract["shared_environment"]["SCHEMII_METADATA_MAXIMUM_CONNECTIONS"]
    )
    limits = profile["metadata_role_budget"]
    budget_source = (root / "src/schemii/common/metadata/capacity.py").read_text()
    require(
        set(limits)
        == {
            "ordinary",
            "control",
            "readiness",
            "migration",
            "recovery",
            "administrative",
        }
        and all(
            type(value) is int
            and value > 0
            and f"{name}: int = {value}\n" in budget_source
            for name, value in limits.items()
        )
        and limits["migration"] == 1
        and limits["recovery"] >= profile["metadata_reserve"] >= 8
        # Single mode has two readiness slots and a dedicated serving session.
        # The isolated PostgreSQL image also reserves three superuser slots.
        and max(metadata + 2 + 1 + profile["metadata_reserve"], sum(limits.values()))
        <= profile["postgres_max_connections"] - 3,
        "Docker: metadata lane or recovery headroom drift",
    )
    require(
        set(contract["dependency_inputs"])
        == {
            "pyproject.toml",
            "constraints.docker.txt",
            "ai/prototype/package.json",
            "ai/prototype/package-lock.json",
        },
        "dependency input inventory drift",
    )
    for name, digest in contract["dependency_inputs"].items():
        require(
            hashlib.sha256((root / name).read_bytes()).hexdigest() == digest,
            f"dependency input drift: {name}",
        )
    metadata_source = (root / "src/schemii/common/metadata/config.py").read_text()
    require(
        f"maximum_connections: int = {metadata}" in metadata_source
        and f'integer("SCHEMII_METADATA_MAXIMUM_CONNECTIONS", {metadata})'
        in metadata_source,
        "shared metadata default drift",
    )
    compose = sections((root / "compose.test.yaml").read_text())
    require(
        set(compose) == set(contract["services"]["docker"]),
        "Docker service inventory drift",
    )
    require(
        '"--no-proxy-headers"' in (root / "Dockerfile").read_text(),
        "ASGI must verify the immediate private peer",
    )
    check_ingress(
        compose["ingress"],
        (root / "dev/ingress/nginx.conf").read_text(),
        profile["ingress"],
    )
    actual = environment(compose["schemii"])
    require(
        actual.get("SCHEMII_TRUSTED_ORIGINS") == "${SCHEMII_STACK_TRUSTED_ORIGINS:-}",
        "application HTTPS origin source drift",
    )
    expected = contract["shared_environment"] | profile["environment"]
    for key, value in expected.items():
        require(actual.get(key) == value, f"Docker setting drift: {key}")
    require(
        "host=metadata-postgres port=5432 " in actual["SCHEMII_METADATA_DSN"],
        "Docker metadata endpoint drift",
    )
    require(
        actual["SCHEMII_METADATA_TARGET_HOST_ALIASES"] == "metadata-postgres",
        "Docker metadata fence alias drift",
    )
    for name in ("metadata-postgres", "demo-postgres"):
        require(
            "    ports:" not in compose[name], f"{name}: database must stay private"
        )
        require(
            f'    command: ["postgres", "-c", "max_connections={profile["postgres_max_connections"]}"]'
            in compose[name],
            f"{name}: PostgreSQL connection budget drift",
        )
    for name, dependency, condition in [
        ("metadata-bootstrap", "metadata-postgres", "service_healthy"),
        ("demo-bootstrap", "demo-postgres", "service_healthy"),
        ("postgres-seed", "demo-bootstrap", "service_completed_successfully"),
        ("schemii", "metadata-bootstrap", "service_completed_successfully"),
        ("schemii", "postgres-seed", "service_completed_successfully"),
    ]:
        require(
            re.search(
                rf"^      {dependency}:\n        condition: {condition}$",
                compose[name],
                re.M,
            )
            is not None,
            f"{name}: missing bootstrap dependency {dependency} ({condition})",
        )
    require(
        "ai-prototype-runtime:\n        condition: service_healthy"
        in compose["schemii"],
        "Pi readiness dependency missing",
    )
    for name, script in [
        ("metadata-bootstrap", "metadata-bootstrap.sh"),
        ("demo-bootstrap", "demo-bootstrap.sh"),
        ("postgres-seed", "seed.sh"),
    ]:
        require(
            '"/bin/sh", "/' in compose[name] and script in compose[name],
            f"{name}: bootstrap command drift",
        )
    require(
        contract["readiness"] in (root / "Dockerfile").read_text()
        and contract["readiness"] in compose["ingress"],
        "Docker readiness drift",
    )
    require(
        "schemii.main:app" in (root / "Dockerfile").read_text(),
        "Docker application fork",
    )
    config = tomllib.loads((root / "dev/schemii.toml").read_text())
    require(
        all(config["postgres"]["connections"][k] == v for k, v in admission.items()),
        "Docker target admission drift",
    )

    for path, value in profile["configuration"].items():
        parts = path.split(".")
        require(
            config[parts[0]][parts[1]][parts[2]] == value
            if len(parts) == 3
            else config[parts[0]][parts[1]] == value,
            f"Docker configuration drift: {path}",
        )

    flags = " ".join(policy["application_role_flags"])
    for name in ("metadata-bootstrap.sh", "demo-bootstrap.sh"):
        sql = (root / "dev/postgres" / name).read_text()
        declarations = re.findall(r"(?:CREATE|ALTER) ROLE %I (.+) PASSWORD %L", sql)
        require(
            declarations == [flags, flags], f"{name}: application role policy drift"
        )
    for source, snippets in {
        "Dockerfile": [
            "--constraint constraints.docker.txt",
            "COPY src ./src",
            "COPY Dockerfile compose.test.yaml start.sh ./",
            "COPY dev/runtime-contract.json dev/runtime_manifest.py ./dev/",
            "COPY dev/instances.sh dev/schemii.toml ./dev/",
            "RUN python dev/runtime_manifest.py --source-commit",
        ],
        "ai/prototype/server.js": ["server.listen(4097, '0.0.0.0');"],
        "ai/prototype/Dockerfile": [
            "npm ci --omit=dev --ignore-scripts",
            "COPY ai/prototype/*.js ./",
        ],
    }.items():
        text = (root / source).read_text()
        for snippet in snippets:
            require(
                snippet in text,
                f"{source}: shared dependency/source boundary missing: {snippet}",
            )
    pins = dict(
        line.split("==")
        for line in (root / "constraints.docker.txt").read_text().splitlines()
        if line and not line.startswith("#")
    )
    require(
        pins == contract["dependencies"]["python"], "Python dependency identity drift"
    )
    package = json.loads((root / "ai/prototype/package.json").read_text())
    lock = json.loads((root / "ai/prototype/package-lock.json").read_text())
    pi = contract["dependencies"]["pi"]
    require(
        package["dependencies"] == {"@earendil-works/pi-ai": pi},
        "Pi dependency inventory/version drift",
    )
    require(
        lock["packages"][""]["dependencies"] == package["dependencies"]
        and lock["packages"]["node_modules/@earendil-works/pi-ai"]["version"] == pi,
        "Pi lock identity drift",
    )
    images = contract["images"]
    dockerfile = (root / "Dockerfile").read_text()
    require(
        re.findall(r"^FROM (\S+)", dockerfile, re.M) == [images["python"]] * 2,
        "Python image identity drift",
    )
    require(
        (root / "ai/prototype/Dockerfile").read_text().splitlines()[0]
        == "FROM " + images["node"],
        "Node image identity drift",
    )
    for name in (
        "metadata-postgres",
        "metadata-bootstrap",
        "demo-postgres",
        "demo-bootstrap",
        "postgres-seed",
    ):
        require(
            f"    image: {images['postgres']}\n" in compose[name],
            f"{name}: PostgreSQL image identity drift",
        )
    require(
        f"    image: {images['ingress']}\n" in compose["ingress"],
        "ingress image identity drift",
    )
    for image, version in (
        ("python", profile["python"]),
        ("node", contract["dependencies"]["node"]),
        ("postgres", contract["dependencies"]["postgresql_major"]),
    ):
        require(
            images[image].startswith(f"{image}:{version}-"),
            f"{image} version does not match the pinned image",
        )
    require(
        package["engines"]["node"]
        == ">=" + contract["dependencies"]["pi_node_minimum"],
        "Pi Node engine requirement drift",
    )
    require(
        tuple(map(int, contract["dependencies"]["node"].split(".")))
        >= tuple(map(int, contract["dependencies"]["pi_node_minimum"].split("."))),
        "Node does not satisfy Pi",
    )
    private = contract["private_state"]
    backup = source_module(root, "dev/recovery/bundle.py")
    require(
        set(backup.PAYLOADS) == set(private["docker_backup_payloads"]),
        "Docker backup boundary drift",
    )
    builder = source_module(root, "dev/runtime_manifest.py")
    require(
        {"dev/runtime-contract.json", *contract["dependency_inputs"]}
        <= set(builder.INPUTS),
        "Docker build manifest missing contract or dependency inputs",
    )
    require(
        {"start.sh", "dev/instances.sh"} <= set(builder.INPUTS),
        "Docker build manifest missing launcher inputs",
    )
    require(
        {prefix + "/" for prefix in builder.PREFIXES}
        == set(contract["shared_sources"]),
        "Docker build manifest source roots drift",
    )
    context_rules = (root / ".dockerignore").read_text().splitlines()
    require(
        (root / "dev/instances.sh").is_file()
        and "dev/*" in context_rules
        and "!dev/instances.sh" in context_rules[context_rules.index("dev/*") + 1 :],
        "Docker context missing isolated launcher helper",
    )
    require(
        "**/*.egg-info" in context_rules,
        "Docker context must exclude generated package metadata",
    )
    for name in private["release_excludes"] + private["release_private_names"]:
        require(
            "**/" + name in context_rules,
            f"Docker private name exclusion missing: {name}",
        )
    for suffix in private["release_private_suffixes"]:
        require(
            "**/*" + suffix in context_rules,
            f"Docker private suffix exclusion missing: {suffix}",
        )
    # Package metadata remains the sole owner of migrations and web assets.
    project = tomllib.loads((root / "pyproject.toml").read_text())
    data = project["tool"]["setuptools"]["package-data"]
    for family in ("common", "schemii", "schemoo", "schemer"):
        require(
            "migrations/*.sql" in data["schemii." + family + ".metadata"],
            f"{family}: migrations excluded from package",
        )
        require(
            any("web/" in pattern for pattern in data["schemii." + family]),
            f"{family}: assets excluded from package",
        )
    return {
        "schema": 1,
        "status": "passed",
        "contract_sha256": hashlib.sha256(
            (root / "dev/runtime-contract.json").read_bytes()
        ).hexdigest(),
        "live_acceptance": "pending",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        result = check(args.root)
        print(json.dumps(result, sort_keys=True))
    except (ParityError, OSError, ValueError, KeyError, IndexError) as error:
        parser.exit(1, f"Runtime parity: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
