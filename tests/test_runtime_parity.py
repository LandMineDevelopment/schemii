"""Check the Compose contract by mutating real source in disposable copies."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil

import pytest

from scripts.check_runtime_parity import ParityError, ROOT, check
from dev.runtime_manifest import manifest


@pytest.fixture
def source(tmp_path):
    for name in (
        ".dockerignore",
        "Dockerfile",
        "compose.test.yaml",
        "pyproject.toml",
        "constraints.docker.txt",
        "README.md",
        "LICENSE",
        "start.sh",
    ):
        shutil.copyfile(ROOT / name, tmp_path / name)
    for name in ("src", "dev", "ai/prototype"):
        shutil.copytree(
            ROOT / name,
            tmp_path / name,
            ignore=shutil.ignore_patterns(
                "__pycache__", "node_modules", ".schemii", "*.pyc"
            ),
        )
    return tmp_path


def change(root, name, old, new):
    path = root / name
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_compose_matches_source_contract_with_live_acceptance_pending():
    result = check()
    assert result["status"] == "passed"
    assert result["live_acceptance"] == "pending"


def test_ingress_limits_only_report_work_and_preserves_retryable_errors():
    nginx = (ROOT / "dev/ingress/nginx.conf").read_text()
    assert nginx.count("limit_conn ") == 1
    rule = re.search(r'location ~ "([^"]+)" \{\s+limit_conn reports [^}]+}', nginx)
    assert rule
    for route in (
        "plan",
        "query/export",
        "dashboards/d/context",
        "dashboards/d/parameter-values",
        "dashboards/d/executions",
        "dashboards/d/tiles/t/executions/stream",
    ):
        assert re.match(rule[1], "/api/v1/schemer/" + route)
    for path in (
        "/schemer-assets/app.js",
        "/api/v1/auth/login",
        "/api/v1/readiness",
        "/api/v1/schemer/dashboards/d",
        "/api/v1/schemer/ai/chats/c/cancel",
        "/api/v1/common/query-executions/q",
        "/api/v1/schemii/workspaces/w/console/sessions/s/cancel",
    ):
        assert not re.match(rule[1], path)

    assert "proxy_pass http://schemii_backend;" in rule[0]
    assert "proxy_intercept_errors off;" in rule[0]
    assert "limit_conn_status 503;" in rule[0]
    assert "error_page 503 = @report_busy;" in rule[0]
    busy = nginx.split("location @report_busy {", 1)[1]
    assert "default_type application/json;" in busy
    assert "add_header Cache-Control no-store always;" in busy
    assert "add_header Retry-After 1 always;" in busy
    assert "add_header X-Request-ID $request_id always;" in busy
    body = re.search(r"return 503 '([^']+)';", busy)
    assert body
    error = json.loads(body[1])["error"]
    assert error["code"] == "ingress_capacity_exceeded"
    assert error["retryable"] is True
    assert error["requestId"] == "$request_id"
    assert error["message"] and error["details"] == {}


@pytest.mark.parametrize(
    ("path", "old", "new", "failure"),
    [
        ("compose.test.yaml", "soft: 4096", "soft: 1024", "ingress resource"),
        (
            "dev/ingress/nginx.conf",
            "worker_connections 3072",
            "worker_connections 256",
            "ingress directive",
        ),
        (
            "dev/ingress/nginx.conf",
            "keepalive_timeout 10s",
            "keepalive_timeout 75s",
            "ingress directive",
        ),
        (
            "compose.test.yaml",
            "  ai-prototype-runtime:\n",
            "  removed-pi:\n",
            "service inventory",
        ),
        (
            "compose.test.yaml",
            "\nvolumes:\n",
            "\n  surprise-service:\n    image: surprise\n\nvolumes:\n",
            "service inventory",
        ),
        (
            "compose.test.yaml",
            'SCHEMII_METADATA_MAXIMUM_CONNECTIONS: "16"',
            'SCHEMII_METADATA_MAXIMUM_CONNECTIONS: "4"',
            "MAXIMUM_CONNECTIONS",
        ),
        (
            "compose.test.yaml",
            '"max_connections=100"',
            '"max_connections=16"',
            "connection budget",
        ),
        (
            "compose.test.yaml",
            "      metadata-postgres:\n        condition: service_healthy",
            "      metadata-postgres:\n        condition: service_started",
            "bootstrap dependency metadata-postgres",
        ),
        (
            "compose.test.yaml",
            "      metadata-bootstrap:\n        condition: service_completed_successfully",
            "      metadata-bootstrap:\n        condition: service_started",
            "bootstrap dependency",
        ),
        ("Dockerfile", "/api/v1/readiness", "/api/v1/health", "readiness"),
        ("Dockerfile", "dev/instances.sh ", "", "shared dependency/source boundary"),
        (".dockerignore", "!dev/instances.sh\n", "", "isolated launcher helper"),
        (".dockerignore", "**/*.egg-info", "*.egg-info", "generated package metadata"),
        ("pyproject.toml", "psycopg[binary]", "psycopg", "dependency input"),
        (
            "constraints.docker.txt",
            "psycopg==3.3.4",
            "psycopg==3.3.3",
            "dependency input",
        ),
        ("ai/prototype/package.json", "0.87.1", "0.87.2", "dependency input"),
        (
            "ai/prototype/package-lock.json",
            '"lockfileVersion": 3',
            '"lockfileVersion": 2',
            "dependency input",
        ),
        (
            "Dockerfile",
            "python:3.12-slim@sha256:2c941e860699f878900b0edc2403613c234d4b32eda3cc9fa7036991a2a63c4a",
            "python:3.13-slim",
            "Python image",
        ),
        (
            "ai/prototype/Dockerfile",
            "node:22.22.2-alpine",
            "node:22.22.3-alpine",
            "Node image",
        ),
        (
            "ai/prototype/server.js",
            "server.listen(4097, '0.0.0.0')",
            "server.listen(4097, '127.0.0.1')",
            "shared dependency/source boundary",
        ),
        (
            "compose.test.yaml",
            "ai-prototype-runtime:\n        condition: service_healthy",
            "ai-prototype-runtime:\n        condition: service_started",
            "Pi readiness",
        ),
        (
            "compose.test.yaml",
            "SCHEMII_METADATA_TARGET_HOST_ALIASES: metadata-postgres",
            "SCHEMII_METADATA_TARGET_HOST_ALIASES: demo-postgres",
            "fence alias",
        ),
        (
            "dev/recovery/bundle.py",
            '"metadata_encryption_key",',
            "",
            "backup boundary",
        ),
        (
            "dev/runtime_manifest.py",
            '    "dev/runtime-contract.json",',
            "",
            "manifest missing contract",
        ),
        (
            "dev/runtime_manifest.py",
            '    "dev/instances.sh",',
            "",
            "manifest missing launcher",
        ),
        (
            "dev/runtime_manifest.py",
            '"dev/postgres")',
            '"dev/other")',
            "source roots",
        ),
        (
            "dev/schemii.toml",
            "maximum_total = 20",
            "maximum_total = 19",
            "target admission",
        ),
        (
            "dev/postgres/metadata-bootstrap.sh",
            "LOGIN NOSUPERUSER NOCREATEDB",
            "LOGIN SUPERUSER NOCREATEDB",
            "role policy",
        ),
        (
            "dev/postgres/demo-bootstrap.sh",
            "NOINHERIT NOREPLICATION",
            "INHERIT REPLICATION",
            "role policy",
        ),
        (
            "src/schemii/common/metadata/config.py",
            "maximum_connections: int = 16",
            "maximum_connections: int = 4",
            "metadata default",
        ),
    ],
)
def test_real_source_drift_fails(source, path, old, new, failure):
    change(source, path, old, new)
    with pytest.raises(ParityError, match=failure):
        check(source)
    if failure == "dependency input":
        with pytest.raises(ValueError, match="Dependency inputs"):
            manifest(source, "a" * 40)


@pytest.mark.parametrize(
    ("key", "value", "failure"),
    [
        ("metadata_reserve", 0, "headroom"),
        ("postgres_max_connections", 20, "headroom"),
        ("reason", "", "runtime reason"),
    ],
)
def test_contract_requires_runtime_rationale_and_recovery_headroom(
    source, key, value, failure
):
    path = source / "dev/runtime-contract.json"
    contract = json.loads(path.read_text())
    contract["platforms"]["docker"][key] = value
    path.write_text(json.dumps(contract))
    with pytest.raises(ParityError, match=failure):
        check(source)


def test_contract_cannot_hide_weakened_postgres_policy(source):
    path = source / "dev/runtime-contract.json"
    contract = json.loads(path.read_text())
    contract["postgresql_policy"]["settings"]["fsync"] = "off"
    path.write_text(json.dumps(contract))
    with pytest.raises(ParityError, match="safety policy"):
        check(source)


def test_contract_cannot_drop_a_dependency_input(source):
    path = source / "dev/runtime-contract.json"
    contract = json.loads(path.read_text())
    del contract["dependency_inputs"]["constraints.docker.txt"]
    path.write_text(json.dumps(contract))
    with pytest.raises(ParityError, match="dependency input inventory"):
        check(source)
    with pytest.raises(ValueError, match="Dependency inputs"):
        manifest(source, "a" * 40)


def test_docker_provenance_binds_source_and_dependencies_not_private_state(tmp_path):
    first = manifest(ROOT, "a" * 40)
    assert first["runtime_contract"]["schema"] == 1
    for name in (
        "constraints.docker.txt",
        "ai/prototype/package-lock.json",
        "dev/runtime-contract.json",
        "src/schemii/main.py",
    ):
        assert len(first["source_files"][name]) == 64
    assert not any(
        set(Path(name).parts)
        & {".schemii", "node_modules", "secrets", "credentials", "backups"}
        for name in first["source_files"]
    )
    assert manifest(ROOT, "a" * 40 + "+dirty")["commit"].endswith("+dirty")
    with pytest.raises(ValueError):
        manifest(tmp_path, "not-a-source-id")


def test_dependency_layers_precede_application_source_and_revision():
    dockerfile = (ROOT / "Dockerfile").read_text()
    builder, runtime = dockerfile.split("\nFROM ")
    backend, package = builder.split("COPY README.md LICENSE ./")
    assert re.findall(r"^COPY (.*)$", backend, re.M) == [
        "pyproject.toml constraints.docker.txt ./"
    ]
    assert '["build-system"]["requires"]' in backend
    assert "pip wheel --no-index --no-build-isolation --no-deps" in package
    dependencies, application = runtime.split("RUN --mount=type=bind,from=builder")
    assert "source=pyproject.toml," in dependencies
    assert "source=constraints.docker.txt," in dependencies
    assert '["project"]["dependencies"]' in dependencies
    assert "--constraint constraints.docker.txt" in dependencies
    assert "source=/wheels,target=/wheels" in application
    assert "COPY --from=builder /wheels" not in runtime
    assert "--no-index" in application and "pip check" in application

    sidecar = (ROOT / "ai/prototype/Dockerfile").read_text()
    node, scripts = sidecar.split("npm ci --omit=dev --ignore-scripts")
    assert re.findall(r"^COPY (.*)$", node, re.M) == [
        "ai/prototype/package.json ai/prototype/package-lock.json ./"
    ]
    for stable, revised in (
        (backend, package),
        (dependencies, application),
        (node, scripts),
    ):
        assert "SCHEMII_SOURCE_COMMIT" not in stable
        assert "ARG SCHEMII_SOURCE_COMMIT" in revised
    assert "org.opencontainers.image.revision=$SCHEMII_SOURCE_COMMIT" in scripts


def test_full_ci_runs_parity_before_expensive_layers():
    from scripts.ci.test_selection import commands

    assert commands("full", "HEAD")[0] == ["python", "scripts/check_runtime_parity.py"]


def stage_docker_builder(source, destination):
    """Stage actual first-stage COPY inputs; never invoke Docker or a server."""
    import shlex
    import fnmatch

    # Exercise the actual recursive basename/suffix rules used for private
    # context inputs. This is deliberately not a general Dockerignore parser.
    recursive = [
        rule.removeprefix("**/")
        for rule in (source / ".dockerignore").read_text().splitlines()
        if rule.startswith("**/")
    ]

    def ignored(directory, names):
        return [
            name
            for name in names
            if name == "__pycache__"
            or any(fnmatch.fnmatchcase(name, rule) for rule in recursive)
        ]

    builder = (source / "Dockerfile").read_text().split("\nFROM ", 1)[0]
    inputs, recorded = builder.split("\nRUN python dev/runtime_manifest.py ")
    before_wheel, _ = recorded.split("\nRUN python -m pip wheel ")
    assert not re.search(r"(?im)^\s*(COPY|ADD)\s", before_wheel), (
        "Builder inputs copied after manifest generation would escape the source hashes"
    )

    destination.mkdir()
    for line in inputs.splitlines():
        if not line.startswith("COPY "):
            continue
        tokens = shlex.split(line)[1:]
        target = destination / tokens[-1]
        for pattern in tokens[:-1]:
            found = list(source.glob(pattern))
            assert found, pattern
            for path in found:
                if path.is_dir():
                    shutil.copytree(
                        path,
                        target,
                        dirs_exist_ok=True,
                        ignore=ignored,
                    )
                else:
                    target.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target / path.name)
    return destination


def test_builder_rejects_copy_between_manifest_and_wheel(source, tmp_path):
    wheel = "RUN python -m pip wheel "
    change(source, "Dockerfile", wheel, f"COPY LICENSE ./src/schemii/\n{wheel}")
    with pytest.raises(AssertionError, match="after manifest generation"):
        stage_docker_builder(source, tmp_path / "docker-stage")


def test_real_docker_copy_inventory_binds_wheel_inputs_and_excludes_private_state(
    source, tmp_path
):
    private_files = (
        "credentials.json",
        "metadata_encryption_key",
        "password.txt",
        ".env",
        ".schemii/state.json",
        "backups/data.sql",
        "logs/request.txt",
        "private/secret.json",
        "secrets/key.json",
        "test-owned.p12",
        "test-owned.pfx",
        "test-owned.pgpass",
        "test-owned.db",
    )
    for prefix in ("src/schemii/common/web/assets", "ai/prototype"):
        for name in private_files:
            private = source / prefix / name
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_text("synthetic-private-marker")
    generated = source / "src/fixture.egg-info/PKG-INFO"
    generated.parent.mkdir()
    generated.write_text("generated by an editable install")
    checkout = manifest(source, "a" * 40)["source_files"]
    assert not any(name.endswith(private_files) for name in checkout)
    assert not any(".egg-info/" in name for name in checkout)
    stage = stage_docker_builder(source, tmp_path / "docker-stage")
    record = manifest(stage, "a" * 40)
    actual = {str(p.relative_to(stage)) for p in stage.rglob("*") if p.is_file()}
    assert set(record["source_files"]) == actual
    assert record["source_files"] == checkout
    helper = "dev/instances.sh"
    expected = hashlib.sha256((source / helper).read_bytes()).hexdigest()
    assert record["source_files"][helper] == expected
    assert not any(
        "synthetic-private-marker" in p.read_text(errors="replace")
        for p in stage.rglob("*")
        if p.is_file()
    )
    for name in ("README.md", "LICENSE", helper):
        before = record["source_files"][name]
        (stage / name).write_text(
            (stage / name).read_text() + "\nchanged test fixture\n"
        )
        assert manifest(stage, "a" * 40)["source_files"][name] != before


@pytest.mark.parametrize(
    ("status", "failure", "expected"),
    [
        ("", False, "a" * 40),
        (" M source", False, "a" * 40 + "+dirty"),
        ("", True, "unknown"),
    ],
)
def test_launcher_provenance_needs_no_host_python_and_does_not_claim_clean_after_failed_git_status(
    tmp_path, status, failure, expected
):
    import os
    import subprocess

    git = tmp_path / "git"
    git.write_text(
        '#!/bin/sh\ncase "$*" in *rev-parse*) printf "%s" "$FIXTURE_COMMIT";; *status*) printf "%s" "$FIXTURE_STATUS"; exit "$FIXTURE_FAILURE";; esac\n'
    )
    git.chmod(0o700)
    source = (ROOT / "start.sh").read_text()
    block = source.split(
        "# Bind each newly built image to its source; content hashes also cover dirty builds.\n",
        1,
    )[1].split("printf 'Building the current Schemii application image", 1)[0]
    assert "python" not in block
    result = subprocess.run(
        ["bash", "-c", block + '\nprintf "%s" "$SCHEMII_SOURCE_COMMIT"'],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:" + os.environ["PATH"],
            "ROOT_DIR": str(tmp_path),
            "FIXTURE_COMMIT": "a" * 40,
            "FIXTURE_STATUS": status,
            "FIXTURE_FAILURE": str(int(failure)),
        },
    )
    assert result.stdout == expected


@pytest.mark.parametrize("suffix", [".p12", ".pfx", ".pgpass", ".db"])
def test_real_docker_context_cannot_lose_private_asset_exclusion(source, suffix):
    change(source, ".dockerignore", "**/*" + suffix + "\n", "")
    with pytest.raises(ParityError, match="private suffix exclusion missing"):
        check(source)


@pytest.mark.parametrize(
    "name", [".schemii", "node_modules", "credentials.json", "metadata_encryption_key"]
)
def test_docker_context_must_exclude_private_names(source, name):
    change(source, ".dockerignore", "**/" + name + "\n", "")
    with pytest.raises(ParityError, match="private name exclusion missing"):
        check(source)
