from __future__ import annotations

import base64
import fcntl
import os
from pathlib import Path
import shutil
import stat
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
START = ROOT / "start.sh"
CANONICAL_ORIGINS = "https://localhost:8001,https://omarchy.taile4f57f.ts.net"


def _install_mock_git(
    tmp_path: Path,
    environment: dict[str, str],
    worktrees: list[Path] | None = None,
    *,
    command_directory: Path | None = None,
) -> None:
    roots = worktrees or [tmp_path / "primary"]
    for path in roots:
        path.mkdir(parents=True, exist_ok=True)
    common_git_directory = tmp_path / "shared-git"
    common_git_directory.mkdir(exist_ok=True)
    worktree_list = tmp_path / "worktrees.txt"
    worktree_list.write_text(
        "\n\n".join(
            f"worktree {path}\nHEAD 0123456789abcdef0123456789abcdef01234567\n"
            + ("branch refs/heads/main" if index == 0 else "detached")
            for index, path in enumerate(roots)
        )
        + "\n",
        encoding="utf-8",
    )
    executable_directory = command_directory or tmp_path
    git = executable_directory / "git"
    git.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  *'rev-parse --path-format=absolute --git-common-dir'*) printf '%s\\n' \"$FAKE_GIT_COMMON_DIRECTORY\" ;;\n"
        "  *'worktree list --porcelain'*) cat -- \"$FAKE_WORKTREE_LIST\" ;;\n"
        "  *) exit 64 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    git.chmod(0o755)
    environment.update(
        {
            "PATH": f"{executable_directory}:{environment.get('PATH', os.defpath)}",
            "FAKE_GIT_COMMON_DIRECTORY": str(common_git_directory),
            "FAKE_WORKTREE_LIST": str(worktree_list),
        }
    )


def _isolated_launcher_environment(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Keep launcher subprocesses away from machine-retained QA and secret state."""
    environment = {
        **os.environ,
        "SCHEMII_QA_STATE_DIRECTORY": str(tmp_path / "qa-state"),
        "SCHEMII_TLS_DIRECTORY": str(tmp_path / "tls"),
        "SCHEMII_SECRET_DIRECTORY": str(tmp_path / "secrets"),
        "SCHEMII_LAUNCH_LOCK_FILE": str(tmp_path / "start.lock"),
    }
    environment.update(overrides)
    return environment


def test_startup_script_owns_the_compose_launch_contract() -> None:
    source = START.read_text(encoding="utf-8")

    assert source.startswith("#!/usr/bin/env bash\nset -Eeuo pipefail")
    assert 'COMPOSE_FILE="${ROOT_DIR}/compose.test.yaml"' in source
    assert 'SCHEMII_TEST_POSTGRES_DB="${SCHEMII_TEST_POSTGRES_DB-schemii_test}"' in source
    assert 'SCHEMII_TEST_POSTGRES_USER="${SCHEMII_TEST_POSTGRES_USER-schemii}"' in source
    assert 'SCHEMII_TEST_POSTGRES_PASSWORD="${SCHEMII_TEST_POSTGRES_PASSWORD-schemii-local-test}"' in source
    assert 'SCHEMII_METADATA_APP_USER="${SCHEMII_METADATA_APP_USER-schemii_metadata_app}"' in source
    assert 'SCHEMII_STARTUP_TIMEOUT="${SCHEMII_STARTUP_TIMEOUT-120}"' in source
    assert 'SCHEMII_TLS_DIRECTORY="${SCHEMII_TLS_DIRECTORY-${ROOT_DIR}/.schemii/tls}"' in source
    assert 'SCHEMII_TLS_CERTIFICATE_DAYS="${SCHEMII_TLS_CERTIFICATE_DAYS-365}"' in source
    assert 'SCHEMII_PRIMARY_WORKTREE_ROOT="$(git --git-dir="$SCHEMII_QA_LOCK_DIRECTORY" worktree list --porcelain' in source
    assert 'SCHEMII_SECRET_DIRECTORY="${SCHEMII_PRIMARY_WORKTREE_ROOT}/.schemii/secrets"' in source
    assert 'SCHEMII_LAUNCH_LOCK_FILE="${SCHEMII_LAUNCH_LOCK_FILE-${ROOT_DIR}/.schemii/start.lock}"' in source
    assert "openssl req -x509" in source
    assert "subjectAltName=DNS:localhost,IP:127.0.0.1" in source
    assert "basicConstraints=critical,CA:FALSE" in source
    assert "extendedKeyUsage=serverAuth" in source
    assert "docker compose version" in source
    assert "docker info" in source
    assert 'exec newgrp docker -c "$restart_command"' in source
    assert 'docker "${compose_args[@]}" build schemii' in source
    assert 'docker "${compose_args[@]}" up --detach --remove-orphans --wait --wait-timeout' in source
    assert 'docker "${compose_args[@]}" logs --no-color --tail 200 schemii' in source
    assert 'docker "${compose_args[@]}" logs --no-color --tail 200 metadata-bootstrap' in source
    assert 'docker "${compose_args[@]}" logs --no-color --tail 200 postgres-seed' in source
    assert 'fail "the application service did not become healthy"' in source
    assert "sudo" not in source
    assert "uvicorn" not in source
    assert "docker.sock" not in source
    assert 'label=com.docker.compose.project=${SCHEMII_STACK_PROJECT}' in source
    assert "label=com.docker.compose.service=postgres" in source
    assert "SCHEMII_METADATA_BOOTSTRAP_PASSWORD_SECRET_FILE" in source
    assert "SCHEMII_METADATA_APP_PASSWORD_SECRET_FILE" in source
    assert "SCHEMII_DEMO_ADMIN_PASSWORD_SECRET_FILE" in source
    assert "SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE" in source
    assert "SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE" in source
    assert "openssl rand -base64 32" in source
    assert "openssl rand -hex 32" in source
    assert "flock --nonblock" in source


def _copy_launcher_worktree(destination: Path) -> None:
    destination.mkdir(parents=True)
    shutil.copy2(START, destination / "start.sh")
    shutil.copy2(ROOT / "compose.test.yaml", destination / "compose.test.yaml")
    manifest = destination / "dev/postgres/demo-scenarios/baseline/manifest.json"
    manifest.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "dev/instances.sh", destination / "dev/instances.sh")
    shutil.copy2(ROOT / "dev/postgres/demo-scenarios/baseline/manifest.json", manifest)


def _mock_launcher_environment(
    tmp_path: Path,
    worktrees: list[Path],
    command_log: Path,
    *,
    tls_directory: Path,
    lock_file: Path,
    qa_state_directory: Path,
    mock_git: bool = True,
) -> dict[str, str]:
    bin_directory = tmp_path / "mock-bin"
    bin_directory.mkdir(exist_ok=True)
    docker = bin_directory / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "printf '%s|secret-files=%s,%s,%s,%s,%s\\n' \"$*\" "
        "\"$SCHEMII_METADATA_BOOTSTRAP_PASSWORD_SECRET_FILE\" "
        "\"$SCHEMII_METADATA_APP_PASSWORD_SECRET_FILE\" "
        "\"$SCHEMII_DEMO_ADMIN_PASSWORD_SECRET_FILE\" "
        "\"$SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE\" "
        "\"$SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE\" >> \"$COMMAND_LOG\"\n"
        "printf 'port=%s|project=%s|trusted=%s|tls=%s|qa=%s|profiles=%s\\n' "
        "\"$SCHEMII_TEST_APP_PORT\" \"$SCHEMII_STACK_PROJECT\" \"$SCHEMII_STACK_TRUSTED_ORIGINS\" "
        "\"$SCHEMII_TEST_TLS_CERTIFICATE\" \"$SCHEMII_QA_STATE_DIRECTORY\" \"$COMPOSE_PROFILES\" >> \"$COMMAND_LOG\"\n"
        "printf 'e2e=%s\\n' \"$SCHEMII_E2E_BASE_URL\" >> \"$COMMAND_LOG\"\n"
        "case \"$*\" in\n"
        "  'volume ls --filter label=com.docker.compose.project='*) printf '%s' \"$FAKE_EXISTING_VOLUMES\" ;;\n"
        "  'ps --filter label=com.docker.compose.project --format '*'.Ports'* )\n"
        "    printf '%s\\n' \"$FAKE_RUNNING_ROWS\"\n"
        "    if [ -n \"$FAKE_RUNNING_FILE\" ] && [ -f \"$FAKE_RUNNING_FILE\" ]; then cat \"$FAKE_RUNNING_FILE\"; fi ;;\n"
        "  *' up --detach '*)\n"
        "    if [ -n \"$FAKE_RUNNING_FILE\" ]; then printf '%s ingress 127.0.0.1:%s->8443/tcp\\n' "
        "\"$SCHEMII_STACK_PROJECT\" \"$SCHEMII_TEST_APP_PORT\" >> \"$FAKE_RUNNING_FILE\"; fi ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    curl = bin_directory / "curl"
    curl.write_text('''#!/bin/sh
case "$*" in
  */api/v1/auth/status) printf '%s\n' '{"enabled":true,"setup_required":false}' ;;
  *) exit 97 ;;
esac
''')
    curl.chmod(0o755)
    ss = bin_directory / "ss"
    ss.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_PORT_LISTENERS"\n')
    ss.chmod(0o755)
    environment = dict(os.environ)
    for name in tuple(environment):
        if name.startswith("SCHEMII_"):
            environment.pop(name)
    environment.update(
        {
            "PATH": f"{bin_directory}:{environment['PATH']}",
            "COMMAND_LOG": str(command_log),
            "SCHEMII_TLS_DIRECTORY": str(tls_directory),
            "SCHEMII_LAUNCH_LOCK_FILE": str(lock_file),
            "SCHEMII_QA_STATE_DIRECTORY": str(qa_state_directory),
            "SCHEMII_STARTUP_TIMEOUT": "7",
            "SCHEMII_TEST_POSTGRES_PASSWORD": "schemii-local-test",
        }
    )
    if mock_git:
        _install_mock_git(tmp_path, environment, worktrees, command_directory=bin_directory)
    return environment


def _run_mocked_launcher(
    worktree: Path, environment: dict[str, str], *arguments: str, trace: bool = False,
) -> subprocess.CompletedProcess[str]:
    fake_docker = Path(environment["PATH"].split(os.pathsep, 1)[0]) / "docker"
    assert shutil.which("docker", path=environment["PATH"]) == str(fake_docker)
    assert fake_docker.parent == worktree.parent / "mock-bin"
    return subprocess.run(
        [*(("bash", "-x") if trace else ()), str(worktree / "start.sh"), *arguments],
        cwd=worktree,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.fixture
def port_launcher(tmp_path: Path):
    return _port_launcher(tmp_path)


def _port_launcher(tmp_path: Path):
    primary, checkout = tmp_path / "primary", tmp_path / "checkout"
    _copy_launcher_worktree(checkout)
    command_log = tmp_path / "commands.log"
    environment = _mock_launcher_environment(
        tmp_path, [primary, checkout], command_log,
        tls_directory=tmp_path / "tls",
        lock_file=tmp_path / "start.lock",
        qa_state_directory=tmp_path / "testing",
    )
    return primary, checkout, command_log, environment


@pytest.mark.parametrize("explicit", [False, True])
def test_canonical_port_keeps_project_state_and_trusted_origins(port_launcher, explicit):
    primary, checkout, command_log, environment = port_launcher
    arguments = ("--port", "8001") if explicit else ()
    if explicit:
        environment["SCHEMII_TEST_APP_PORT"] = "8123"
    result = _run_mocked_launcher(checkout, environment, *arguments)

    assert result.returncode == 0, result.stderr
    assert "Schemii is ready at https://localhost:8001/" in result.stdout
    assert "Isolated Schemii stack" not in result.stdout
    commands = command_log.read_text()
    assert "--project-name schemii-test " in commands
    assert f"port=8001|project=schemii-test|trusted={CANONICAL_ORIGINS}|" in commands
    assert f"secret-files={primary}/.schemii/secrets/metadata_password" in commands
    assert f"tls={environment['SCHEMII_TLS_DIRECTORY']}/localhost.crt|qa={environment['SCHEMII_QA_STATE_DIRECTORY']}|" in commands
    assert Path(environment["SCHEMII_LAUNCH_LOCK_FILE"]).is_file()
    assert (primary.parent / "shared-git/qa-deployment.lock").is_file()
    assert (primary.parent / "shared-git/qa-startup.lock").is_file()
    assert not (primary / ".schemii/isolated").exists()


@pytest.mark.parametrize("arguments", [(), ("--port", "08123", "--port", "8123")])
def test_isolated_port_owns_compose_project_and_ignores_canonical_paths(port_launcher, arguments):
    primary, checkout, command_log, environment = port_launcher
    environment.update(
        SCHEMII_TEST_APP_PORT="invalid-but-overridden" if arguments else "8123",
        SCHEMII_STACK_PROJECT="schemii-test",
        SCHEMII_STACK_TRUSTED_ORIGINS="https://localhost:8001",
        SCHEMII_SECRET_DIRECTORY=str(primary / ".schemii/secrets"),
        COMPOSE_PROFILES="demo-fixture",
    )
    canonical_qa = Path(environment["SCHEMII_QA_STATE_DIRECTORY"])
    canonical_qa.mkdir()
    (canonical_qa / "registry.json").touch()
    local_overlay = checkout / ".schemii/compose.local.yaml"
    local_overlay.parent.mkdir()
    local_overlay.touch()

    result = _run_mocked_launcher(checkout, environment, *arguments)

    assert result.returncode == 0, result.stderr
    project = "schemii-test-inst-1"
    state = primary / ".schemii/isolated/inst-1"
    assert f"Isolated Schemii stack {project} on https://localhost:8123" in result.stdout
    assert f"QA state: {state}/testing" in result.stdout
    for suffix in ("/", "/api-map", "/db-map", "/login"):
        assert f"https://localhost:8123{suffix}" in result.stdout
    assert "omarchy.taile4f57f.ts.net" not in result.stdout
    commands = command_log.read_text()
    assert f"--project-name {project} " in commands
    assert "--env-file /dev/null" in commands
    assert f"label=com.docker.compose.project={project} " in commands
    assert f"port=8123|project={project}|trusted=https://localhost:8123|" in commands
    assert "e2e=https://localhost:8123" in commands
    assert f"secret-files={state}/secrets/metadata_password" in commands
    assert f"tls={state}/tls/localhost.crt|qa={state}/testing|profiles=\n" in commands
    assert "--project-name schemii-test " not in commands
    assert "label=com.docker.compose.project=schemii-test " not in commands
    assert "testing/compose.yaml" not in commands
    assert "compose.local.yaml" not in commands
    assert not (primary / ".schemii/secrets").exists()
    assert not Path(environment["SCHEMII_TLS_DIRECTORY"]).exists()
    assert not Path(environment["SCHEMII_LAUNCH_LOCK_FILE"]).exists()
    assert not list((primary.parent / "shared-git").iterdir())
    assert sorted(path.name for path in state.glob("*.lock")) == [
        "qa-deployment.lock", "qa-startup.lock", "start.lock",
    ]


@pytest.mark.parametrize(("arguments", "error"), [
    (("--port",), "--port requires auto or an integer"),
    (("--port", "1023"), "--port requires auto or an integer"),
    (("--port", "65536"), "--port requires auto or an integer"),
    (("--port", "18446744073709559617"), "--port requires auto or an integer"),
    (("--port", "+8123"), "--port requires auto or an integer"),
    (("--port", "8123", "--port", "8001"), "conflicting --port options"),
])
def test_bad_port_flags_fail_before_docker(port_launcher, arguments, error):
    _, checkout, command_log, environment = port_launcher
    result = _run_mocked_launcher(checkout, environment, *arguments)

    assert result.returncode != 0
    assert error in result.stderr
    assert not command_log.exists()


@pytest.mark.parametrize("action", [
    "--demo", "--reset-demo", "--reset-migration-demo", "--list-demo-scenarios",
    "--backup", "--verify-backup", "--restore-backup-new", "--remove-legacy-ai-data",
    "--prepare-testing", "--reset-testing", "--check-testing-reset", "--verify-testing",
    "--prepare-testing-writable", "--reset-testing-writable", "--verify-testing-writable",
    "--ai-prototype", "--test-ai-prototype", "--test-ai-metadata",
])
def test_nondefault_port_refuses_every_other_action_before_docker(port_launcher, action):
    primary, checkout, command_log, environment = port_launcher
    result = _run_mocked_launcher(checkout, {**environment, "SCHEMII_TEST_APP_PORT": "8123"}, action)

    assert result.returncode != 0
    assert f"{action} requires the canonical port 8001" in result.stderr
    assert not command_log.exists()
    assert not (primary / ".schemii").exists()


@pytest.mark.parametrize(("name", "value"), [
    ("SCHEMII_RESET_MIGRATION_DEMO", "1"),
    ("SCHEMII_RUNTIME_RECEIPT", "/canonical-receipt"),
    ("SCHEMII_START_TIMING_FILE", "/canonical-receipt"),
])
def test_isolated_start_refuses_canonical_environment_actions(port_launcher, name, value):
    _, checkout, command_log, environment = port_launcher
    result = _run_mocked_launcher(checkout, {**environment, name: value}, "--port", "8123")

    assert result.returncode != 0
    assert "requires the canonical port 8001" in result.stderr or "require the canonical port 8001" in result.stderr
    assert not command_log.exists()


@pytest.mark.parametrize("own_ingress", [False, True])
def test_isolated_start_refuses_an_occupied_port_except_its_own_ingress(port_launcher, own_ingress):
    primary, checkout, command_log, environment = port_launcher
    environment["FAKE_PORT_LISTENERS"] = "LISTEN 0 4096 127.0.0.1:8123 0.0.0.0:*"
    if own_ingress:
        environment["FAKE_RUNNING_ROWS"] = "schemii-test-review ingress 80/tcp, 127.0.0.1:8123->8443/tcp"
        state = primary / ".schemii/isolated/review"
        state.mkdir(parents=True)
        (state / "last-port").write_text("8123\n")
    result = _run_mocked_launcher(checkout, environment, "--name", "review", "--port", "8123")

    commands = command_log.read_text()
    assert "ps --filter label=com.docker.compose.project" in commands
    assert (result.returncode == 0) == own_ingress
    if not own_ingress:
        assert "port 8123 is already in use" in result.stderr
        assert " build " not in commands and " rm " not in commands
        assert not (primary / ".schemii/isolated/review/tls").exists()


def test_isolated_launch_rejects_an_additional_ipv6_listener(port_launcher):
    _, checkout, command_log, environment = port_launcher
    environment["FAKE_PORT_LISTENERS"] = (
        "LISTEN 0 4096 127.0.0.1:8123 0.0.0.0:*\nLISTEN 0 4096 [::1]:8123 [::]:*"
    )
    result = _run_mocked_launcher(checkout, environment, "--port", "8123")

    assert result.returncode != 0
    assert "port 8123 is already in use" in result.stderr
    assert " build " not in command_log.read_text()


def test_isolated_logs_do_not_create_state_or_check_port_ownership(port_launcher):
    primary, checkout, command_log, environment = port_launcher
    environment["FAKE_PORT_LISTENERS"] = "LISTEN 0 4096 127.0.0.1:8123 0.0.0.0:*"
    state = primary / ".schemii/isolated/review"
    state.mkdir(parents=True)
    result = _run_mocked_launcher(checkout, environment, "--logs", "ingress", "--name", "review")

    assert result.returncode == 0, result.stderr
    commands = command_log.read_text()
    assert "--project-name schemii-test-review " in commands
    assert "logs --no-color --tail 200 ingress" in commands
    assert "label=com.docker.compose.project" not in commands
    assert not list(state.iterdir())


def test_fresh_worktree_reuses_primary_worktree_secrets_without_exposing_them(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    fresh = tmp_path / "fresh"
    _copy_launcher_worktree(primary)
    _copy_launcher_worktree(fresh)
    secret_directory = primary / ".schemii/secrets"
    secret_directory.mkdir(parents=True, mode=0o750)
    known_good = {
        "metadata_password": b"retained-metadata-bootstrap-secret\n",
        "metadata_app_password": b"retained-metadata-app-secret\n",
        "demo_admin_password": b"retained-demo-admin-secret\n",
        "demo_target_password": b"schemii-local-test\n",
        "metadata_encryption_key": base64.b64encode(bytes(range(32))) + b"\n",
        "opencode_password": b"retained-opencode-secret\n",
        "account_setup_token": b"retained-account-setup-secret\n",
    }
    for name, value in known_good.items():
        path = secret_directory / name
        path.write_bytes(value)
        path.chmod(0o640)
    secret_directory.chmod(0o750)

    command_log = tmp_path / "commands.log"
    environment = _mock_launcher_environment(
        tmp_path,
        [primary, fresh],
        command_log,
        tls_directory=tmp_path / "tls-fresh",
        lock_file=tmp_path / "launch-fresh.lock",
        qa_state_directory=fresh / ".schemii/testing",
    )
    environment.pop("SCHEMII_SECRET_DIRECTORY", None)
    result = _run_mocked_launcher(fresh, environment)

    output = result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    assert "Schemii is ready at https://localhost:8001/" in result.stdout
    assert all(value.strip().decode() not in output for value in known_good.values())
    assert all((secret_directory / name).read_bytes() == value for name, value in known_good.items())
    assert not (fresh / ".schemii/secrets").exists()
    commands = command_log.read_text(encoding="utf-8")
    assert f"secret-files={secret_directory / 'metadata_password'}" in commands
    assert f"{secret_directory / 'metadata_app_password'}" in commands
    assert str(fresh / ".schemii/secrets") not in commands


def test_linked_worktree_git_file_reuses_primary_secret_bytes(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    fresh = tmp_path / "fresh"
    _copy_launcher_worktree(primary)
    for args in (
        ["git", "-C", str(primary), "init", "-b", "main"],
        ["git", "-C", str(primary), "config", "user.name", "Startup Test"],
        ["git", "-C", str(primary), "config", "user.email", "startup-test@example.invalid"],
        ["git", "-C", str(primary), "add", "start.sh", "compose.test.yaml", "dev"],
        ["git", "-C", str(primary), "commit", "-m", "startup test fixture"],
        ["git", "-C", str(primary), "worktree", "add", "-b", "fresh", str(fresh)],
    ):
        subprocess.run(args, capture_output=True, text=True, check=True, timeout=10)

    assert (primary / ".git").is_dir()
    assert (fresh / ".git").is_file()
    common_git_directory = subprocess.run(
        ["git", "-C", str(fresh), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()
    assert Path(common_git_directory) == primary / ".git"

    secret_directory = primary / ".schemii/secrets"
    secret_directory.mkdir(parents=True, mode=0o750)
    known_good_password = b"retained-primary-bootstrap-password\n"
    (secret_directory / "metadata_password").write_bytes(known_good_password)
    (secret_directory / "demo_target_password").write_text("schemii-local-test\n", encoding="utf-8")
    for path in secret_directory.iterdir():
        path.chmod(0o640)

    command_log = tmp_path / "commands.log"
    environment = _mock_launcher_environment(
        tmp_path,
        [primary, fresh],
        command_log,
        tls_directory=tmp_path / "tls-fresh",
        lock_file=tmp_path / "launch-fresh.lock",
        qa_state_directory=fresh / ".schemii/testing",
        mock_git=False,
    )
    environment.pop("SCHEMII_SECRET_DIRECTORY", None)
    result = _run_mocked_launcher(fresh, environment)

    output = result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    assert known_good_password.decode().strip() not in output
    assert (secret_directory / "metadata_password").read_bytes() == known_good_password
    assert not (fresh / ".schemii/secrets").exists()
    assert str(secret_directory / "metadata_password") in command_log.read_text(encoding="utf-8")


def test_first_fresh_worktree_launch_uses_stable_primary_secret_owner(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    first = tmp_path / "fresh-one"
    second = tmp_path / "fresh-two"
    for worktree in (primary, first, second):
        _copy_launcher_worktree(worktree)
    secret_directory = primary / ".schemii/secrets"
    command_log = tmp_path / "commands.log"
    first_environment = _mock_launcher_environment(
        tmp_path,
        [primary, first, second],
        command_log,
        tls_directory=tmp_path / "tls-one",
        lock_file=tmp_path / "launch-one.lock",
        qa_state_directory=first / ".schemii/testing",
    )
    first_environment.pop("SCHEMII_SECRET_DIRECTORY", None)
    first_result = _run_mocked_launcher(first, first_environment)

    assert first_result.returncode == 0, first_result.stderr
    assert secret_directory.is_dir()
    assert not (first / ".schemii/secrets").exists()
    retained = {path.name: path.read_bytes() for path in secret_directory.iterdir() if path.is_file()}
    assert {"metadata_password", "demo_admin_password", "metadata_encryption_key"}.issubset(retained)

    second_environment = _mock_launcher_environment(
        tmp_path,
        [primary, first, second],
        command_log,
        tls_directory=tmp_path / "tls-two",
        lock_file=tmp_path / "launch-two.lock",
        qa_state_directory=second / ".schemii/testing",
    )
    second_environment.pop("SCHEMII_SECRET_DIRECTORY", None)
    second_result = _run_mocked_launcher(second, second_environment)

    assert second_result.returncode == 0, second_result.stderr
    assert not (second / ".schemii/secrets").exists()
    assert all((secret_directory / name).read_bytes() == value for name, value in retained.items())


def test_startup_script_rejects_invalid_configuration_before_requesting_privilege(tmp_path: Path) -> None:
    environment = _isolated_launcher_environment(tmp_path, SCHEMII_TEST_APP_PORT="80")
    _install_mock_git(tmp_path, environment)

    result = subprocess.run(
        [str(START)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode != 0
    assert "SCHEMII_TEST_APP_PORT must be an integer from 1024 through 65535" in result.stderr
    assert "Refreshing this process" not in result.stdout


def test_startup_script_rejects_empty_database_configuration(tmp_path: Path) -> None:
    environment = _isolated_launcher_environment(tmp_path, SCHEMII_TEST_POSTGRES_DB="")
    _install_mock_git(tmp_path, environment)

    result = subprocess.run(
        [str(START)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode != 0
    assert "SCHEMII_TEST_POSTGRES_DB must not be empty" in result.stderr


def test_pi_runtime_is_default_and_normal_restart_cannot_redirect_it(tmp_path: Path) -> None:
    command_log = tmp_path / "commands.log"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "printf '%s|pi=%s\\n' \"$*\" \"$SCHEMII_PI_PROTOTYPE_URL\" >> \"$COMMAND_LOG\"\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    environment = _isolated_launcher_environment(
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        COMMAND_LOG=str(command_log),
    )
    _install_mock_git(tmp_path, environment)
    enabled = subprocess.run(
        [str(START), "--ai-prototype"], cwd=ROOT, env=environment,
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert enabled.returncode == 0, enabled.stderr
    commands = command_log.read_text(encoding="utf-8")
    assert "--profile ai-prototype-runtime build schemii ai-prototype-runtime|pi=http://ai-prototype-runtime:4097" in commands
    assert "--profile ai-prototype-runtime up --detach --remove-orphans --wait" in commands
    assert "build schemii opencode" not in commands
    assert "run --rm --no-deps -T ai-prototype" not in commands
    command_log.write_text("", encoding="utf-8")
    restarted = subprocess.run(
        [str(START)], cwd=ROOT,
        env={**environment, "SCHEMII_PI_PROTOTYPE_URL": "http://untrusted.invalid"},
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert restarted.returncode == 0, restarted.stderr
    commands = command_log.read_text(encoding="utf-8")
    assert "build schemii ai-prototype-runtime|pi=http://ai-prototype-runtime:4097" in commands
    assert "build schemii opencode" not in commands
    assert "rm --stop --force ai-prototype-runtime|pi=http://ai-prototype-runtime:4097" in commands
    assert "--profile ai-prototype-runtime up --detach --remove-orphans --wait" in commands
    assert "untrusted.invalid" not in commands


def test_startup_script_builds_waits_and_reports_compose_state(tmp_path: Path) -> None:
    command_log = tmp_path / "commands.log"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "printf 'docker:%s|port=%s|db=%s|user=%s|cert=%s|key=%s\\n' \"$*\" \"$SCHEMII_TEST_APP_PORT\" "
        "\"$SCHEMII_TEST_POSTGRES_DB\" \"$SCHEMII_TEST_POSTGRES_USER\" \"$SCHEMII_TEST_TLS_CERTIFICATE\" "
        "\"$SCHEMII_TEST_TLS_PRIVATE_KEY\" >> \"$COMMAND_LOG\"\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    tls_directory = tmp_path / "tls"
    environment = _isolated_launcher_environment(
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        COMMAND_LOG=str(command_log),
        SCHEMII_TEST_POSTGRES_DB="startup_db",
        SCHEMII_TEST_POSTGRES_USER="startup_user",
        SCHEMII_TEST_POSTGRES_PASSWORD="local-test-password",
        SCHEMII_STARTUP_TIMEOUT="7",
        SCHEMII_TLS_DIRECTORY=str(tls_directory),
    )
    _install_mock_git(tmp_path, environment)

    result = subprocess.run(
        [str(START)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Schemii is ready at https://localhost:8001/" in result.stdout
    commands = command_log.read_text(encoding="utf-8")
    # Developer-local host routing may add this overlay; it does not alter the
    # build/restart contract being asserted here.
    commands = commands.replace(f" --file {ROOT / '.schemii/compose.local.yaml'}", "")
    assert "docker:compose version" in commands
    assert "docker:info" in commands
    assert (
        f"compose --project-name schemii-test --project-directory {ROOT} --file {ROOT / 'compose.test.yaml'} "
        "--profile ai-prototype-runtime build schemii ai-prototype-runtime"
    ) in commands
    assert (
        f"compose --project-name schemii-test --project-directory {ROOT} --file {ROOT / 'compose.test.yaml'} "
        "--profile ai-prototype-runtime rm --stop --force ingress schemii metadata-bootstrap"
    ) in commands
    assert (
        f"compose --project-name schemii-test --project-directory {ROOT} --file {ROOT / 'compose.test.yaml'} "
        "--profile ai-prototype-runtime up --detach --remove-orphans --wait --wait-timeout 7"
    ) in commands
    assert f"compose --project-name schemii-test --project-directory {ROOT} --file {ROOT / 'compose.test.yaml'} --profile ai-prototype-runtime ps" in commands
    assert "port=8001|db=startup_db|user=startup_user" in commands
    certificate = tls_directory / "localhost.crt"
    private_key = tls_directory / "localhost.key"
    assert f"cert={certificate}|key={private_key}" in commands
    assert stat.S_IMODE(certificate.stat().st_mode) == 0o644
    assert stat.S_IMODE(private_key.stat().st_mode) == 0o640
    metadata_password = tmp_path / "secrets" / "metadata_password"
    metadata_app_password = tmp_path / "secrets" / "metadata_app_password"
    demo_admin_password = tmp_path / "secrets" / "demo_admin_password"
    demo_target_password = tmp_path / "secrets" / "demo_target_password"
    metadata_key = tmp_path / "secrets" / "metadata_encryption_key"
    assert metadata_password.read_text(encoding="utf-8").strip()
    assert demo_target_password.read_text(encoding="utf-8") == "local-test-password\n"
    assert stat.S_IMODE(metadata_password.stat().st_mode) == 0o640
    assert stat.S_IMODE(metadata_app_password.stat().st_mode) == 0o640
    assert stat.S_IMODE(demo_admin_password.stat().st_mode) == 0o640
    assert stat.S_IMODE(demo_target_password.stat().st_mode) == 0o640
    assert stat.S_IMODE(metadata_key.stat().st_mode) == 0o640
    assert not (tmp_path / "primary/.schemii/secrets").exists()
    certificate_details = subprocess.run(
        ["openssl", "x509", "-in", str(certificate), "-noout", "-ext", "subjectAltName"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    assert "DNS:localhost" in certificate_details
    assert "IP Address:127.0.0.1" in certificate_details
    basic_constraints = subprocess.run(
        ["openssl", "x509", "-in", str(certificate), "-noout", "-ext", "basicConstraints"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    assert "CA:FALSE" in basic_constraints
    purposes = subprocess.run(
        ["openssl", "x509", "-in", str(certificate), "-noout", "-purpose"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout
    assert "SSL server : Yes" in purposes

    certificate_bytes = certificate.read_bytes()
    metadata_password_bytes = metadata_password.read_bytes()
    encryption_key_bytes = metadata_key.read_bytes()
    metadata_app_password_bytes = metadata_app_password.read_bytes()
    demo_admin_password_bytes = demo_admin_password.read_bytes()
    command_log.write_text("", encoding="utf-8")
    second_result = subprocess.run(
        [str(START)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert second_result.returncode == 0, second_result.stderr
    assert "Creating a persistent local HTTPS certificate" not in second_result.stdout
    assert certificate.read_bytes() == certificate_bytes
    assert metadata_password.read_bytes() == metadata_password_bytes
    assert metadata_key.read_bytes() == encryption_key_bytes
    assert metadata_app_password.read_bytes() == metadata_app_password_bytes
    assert demo_admin_password.read_bytes() == demo_admin_password_bytes
    second_commands = command_log.read_text(encoding="utf-8")
    assert "rm --stop --force ingress schemii metadata-bootstrap" in second_commands
    assert "build schemii ai-prototype-runtime" in second_commands
    assert "build schemii opencode" not in second_commands


def test_startup_preserves_a_provisioned_qa_overlay_using_resolved_compose_config(
    tmp_path: Path,
) -> None:
    command_log = tmp_path / "commands.log"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "printf 'docker:%s|qa_allowed=%s\\n' \"$*\" \"${SCHEMII_QA_EFFECTIVE_ALLOWED_TARGET_HOSTS-}\" >> \"$COMMAND_LOG\"\n"
        "case \"$*\" in\n"
        "  *' config --format json')\n"
        "    printf '%s\\n' '{\"services\":{\"schemii\":{\"environment\":{\"SCHEMII_ALLOWED_TARGET_HOSTS\":\"organization-postgres\"}}}}'\n"
        "    ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)

    qa_state_directory = tmp_path / "qa-state"
    qa_state_directory.mkdir(mode=0o700)
    qa_state_directory.chmod(0o700)
    qa_registry = qa_state_directory / "registry.json"
    qa_registry.write_text('{"fixture":"synthetic test state"}\n', encoding="utf-8")
    qa_registry_before = qa_registry.read_bytes()

    environment = _isolated_launcher_environment(
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        COMMAND_LOG=str(command_log),
        SCHEMII_QA_STATE_DIRECTORY=str(qa_state_directory),
    )
    _install_mock_git(tmp_path, environment)
    result = subprocess.run(
        [str(START)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    commands = command_log.read_text(encoding="utf-8")
    command_lines = commands.splitlines()
    assert any(
        f"--file {ROOT / 'testing/compose.yaml'}" in line
        and "config --format json|qa_allowed=" in line
        for line in command_lines
    )
    assert any(
        f"--file {ROOT / 'testing/egress.yaml'}" in line
        and "qa_allowed=organization-postgres,qa-postgres" in line
        for line in command_lines
    )
    assert qa_registry.read_bytes() == qa_registry_before
    writable_credentials = qa_state_directory / "writable-credentials.tsv"
    assert writable_credentials.read_bytes() == b""
    assert stat.S_IMODE(writable_credentials.stat().st_mode) == 0o600
    assert not (qa_state_directory / "database-credentials.tsv").exists()


def test_startup_rejects_a_password_change_that_would_desynchronize_persisted_roles(
    tmp_path: Path,
) -> None:
    command_log = tmp_path / "commands.log"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "printf 'docker:%s\\n' \"$*\" >> \"$COMMAND_LOG\"\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    environment = _isolated_launcher_environment(
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        COMMAND_LOG=str(command_log),
        SCHEMII_TEST_POSTGRES_PASSWORD="replacement-password",
    )
    _install_mock_git(tmp_path, environment)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "demo_target_password").write_text(
        "original-password\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [str(START)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode != 0
    assert "does not match the persisted demo-target-password secret" in result.stderr
    assert "build schemii" not in command_log.read_text(encoding="utf-8")
    assert "rm --stop" not in command_log.read_text(encoding="utf-8")


def test_startup_rejects_a_concurrent_lifecycle_before_mutating_state(
    tmp_path: Path,
) -> None:
    command_log = tmp_path / "commands.log"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "printf 'docker:%s\\n' \"$*\" >> \"$COMMAND_LOG\"\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    lock_file = tmp_path / "start.lock"
    lock_file.touch()
    environment = _isolated_launcher_environment(
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        COMMAND_LOG=str(command_log),
        SCHEMII_LAUNCH_LOCK_FILE=str(lock_file),
    )
    _install_mock_git(tmp_path, environment)

    with lock_file.open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(
            [str(START)],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    assert result.returncode != 0
    assert "another ./start.sh lifecycle operation is already running" in result.stderr
    commands = command_log.read_text(encoding="utf-8")
    assert "build schemii" not in commands
    assert "rm --stop" not in commands


def _demo_launcher_fixture(tmp_path: Path):
    primary, worktree = tmp_path / "primary", tmp_path / "demo-checkout"
    _copy_launcher_worktree(primary)
    _copy_launcher_worktree(worktree)
    command_log = tmp_path / "demo-commands.log"
    environment = _mock_launcher_environment(
        tmp_path,
        [primary, worktree],
        command_log,
        tls_directory=tmp_path / "tls",
        lock_file=tmp_path / "launch.lock",
        qa_state_directory=tmp_path / "qa",
    )
    environment["SCHEMII_SECRET_DIRECTORY"] = str(tmp_path / "secrets")
    helper = worktree / "dev/demo/prepare.py"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "mode = sys.argv[1]\n"
        "with Path(os.environ['COMMAND_LOG']).open('a') as log:\n"
        "    log.write('helper:' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "if mode == 'request':\n"
        "    if os.environ.get('FAIL_DEMO_REQUEST'): sys.exit(41)\n"
        "    print(json.dumps({'password': 'PRIVATE_DEMO_STDIN_SENTINEL'}))\n"
        "else:\n"
        "    assert json.load(sys.stdin)['workspace_id'].startswith('ws_')\n"
        "    if os.environ.get('FAIL_DEMO_VERIFY'): sys.exit(43)\n"
        "    print('Verified demo workspace and actual database rows')\n",
        encoding="utf-8",
    )
    (tmp_path / "mock-bin/docker").write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  *' exec -T schemii python -c '*)\n"
        "    printf 'runtime:provision\\n' >> \"$COMMAND_LOG\"\n"
        "    cat >/dev/null\n"
        "    [ -z \"$FAIL_DEMO_PROVISION\" ] || exit 42\n"
        "    printf '{\"workspace_id\":\"ws_0123456789abcdef0123456789abcdef\"}\\n' ;;\n"
        "  *'up --detach --remove-orphans --wait'*)\n"
        "    printf 'runtime:health-reset=%s\\n' \"$SCHEMII_RESET_MIGRATION_DEMO\" >> \"$COMMAND_LOG\"\n"
        "    [ -z \"$FAIL_DEMO_HEALTH\" ] || exit 40 ;;\n"
        "  *) printf 'runtime:%s\\n' \"$*\" >> \"$COMMAND_LOG\" ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    return primary, worktree, environment, command_log


def _run_demo_launcher(worktree: Path, environment: dict[str, str]):
    return subprocess.run(
        [str(worktree / "start.sh"), "--demo"],
        cwd=worktree,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def test_demo_launch_prepares_after_health_and_verifies_before_ready(tmp_path: Path):
    primary, worktree, environment, commands = _demo_launcher_fixture(tmp_path)
    environment["SCHEMII_RESET_MIGRATION_DEMO"] = "1"
    result = _run_demo_launcher(worktree, environment)

    assert result.returncode == 0, result.stderr
    events = commands.read_text()
    assert events.index("runtime:health-reset=0") < events.index("helper:request")
    assert events.index("runtime:provision") < events.index("helper:verify")
    assert f"--state-directory {primary}/.schemii/demo" in events
    assert "--target-database schemii_test --target-username schemii" in events
    assert "--origin https://localhost:8001" in events
    assert "--preview-origin https://omarchy.taile4f57f.ts.net" in events
    assert "demo-fixture" not in events
    assert "PRIVATE_DEMO_STDIN_SENTINEL" not in result.stdout + result.stderr
    assert result.stdout.index("Verified demo workspace") < result.stdout.index("Schemii is ready")


def test_demo_launch_propagates_each_failure_without_announcing_ready(tmp_path: Path):
    failures = {
        "FAIL_DEMO_HEALTH": "the application service did not become healthy",
        "FAIL_DEMO_REQUEST": "demo account and database preparation failed",
        "FAIL_DEMO_PROVISION": "demo account and database preparation failed",
        "FAIL_DEMO_VERIFY": "demo readiness verification failed",
    }
    for flag, message in failures.items():
        case = tmp_path / flag
        case.mkdir()
        _, worktree, environment, commands = _demo_launcher_fixture(case)
        environment[flag] = "1"
        result = _run_demo_launcher(worktree, environment)

        assert result.returncode != 0
        assert message in result.stderr
        assert "Schemii is ready" not in result.stdout
        assert "PRIVATE_DEMO_STDIN_SENTINEL" not in result.stdout + result.stderr
        if flag == "FAIL_DEMO_HEALTH":
            assert "helper:request" not in commands.read_text()


def test_demo_launch_rejects_relative_private_state_before_runtime(tmp_path: Path):
    _, worktree, environment, commands = _demo_launcher_fixture(tmp_path)
    environment["SCHEMII_DEMO_STATE_DIRECTORY"] = "relative-demo-state"
    result = _run_demo_launcher(worktree, environment)

    assert result.returncode != 0
    assert "demo state directory must be an absolute path" in result.stderr
    assert not commands.exists()


def test_canonical_compose_contract_offline(port_launcher, monkeypatch):
    import json
    import re

    from schemii.common.auth.middleware import default_trusted_origins

    primary, checkout, command_log, environment = port_launcher
    for name in (
        "SCHEMII_TLS_DIRECTORY", "SCHEMII_LAUNCH_LOCK_FILE", "SCHEMII_QA_STATE_DIRECTORY",
        "SCHEMII_TEST_POSTGRES_PASSWORD", "SCHEMII_STARTUP_TIMEOUT",
    ):
        environment.pop(name, None)

    # Keep ambient preview overrides out of the canonical defaults. Capture only
    # interpolation inputs and QA paths, never the generated secret values.
    compose = checkout / "compose.test.yaml"
    source = compose.read_text()
    expression = re.compile(r"\$\{([A-Z0-9_]+):-([^}]+)\}")
    inputs = expression.findall(source)
    names = sorted({"SCHEMII_QA_STATE_DIRECTORY"} | {name for name, _ in inputs})
    assert all("PASSWORD" not in name or name.endswith("_FILE") for name in names)
    for name in names:
        environment.pop(name, None)
    docker = checkout.parent / "mock-bin/docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"names = {names!r}\n"
        "entry = {'argv': sys.argv[1:]}\n"
        "if 'build' in sys.argv or 'up' in sys.argv:\n"
        "    entry['env'] = {k: os.environ[k] for k in names if k in os.environ}\n"
        "    entry['locks'] = [os.readlink(f'/proc/self/fd/{fd}') for fd in (3, 4)]\n"
        "with open(os.environ['COMMAND_LOG'], 'a') as log:\n"
        "    log.write(json.dumps(entry) + '\\n')\n"
    )

    result = _run_mocked_launcher(checkout, environment)
    assert result.returncode == 0, result.stderr
    commands = [json.loads(line) for line in command_log.read_text().splitlines()]
    prefix = [
        "compose", "--project-name", "schemii-test", "--project-directory", str(checkout),
        "--file", str(compose), "--profile", "ai-prototype-runtime",
    ]
    assert [command["argv"] for command in commands] == [
        ["compose", "version"],
        ["info"],
        [*prefix, "build", "schemii", "ai-prototype-runtime"],
        [*prefix, "rm", "--stop", "--force", "ingress", "schemii", "metadata-bootstrap", "demo-bootstrap"],
        [*prefix, "--profile", "ai-prototype-runtime", "rm", "--stop", "--force", "ai-prototype-runtime"],
        ["ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=schemii-test",
         "--filter", "label=com.docker.compose.service=postgres"],
        [*prefix, "up", "--detach", "--remove-orphans", "--wait", "--wait-timeout", "120"],
        [*prefix, "ps"],
    ]

    monkeypatch.delenv("SCHEMII_TEST_APP_PORT", raising=False)
    assert default_trusted_origins() == CANONICAL_ORIGINS
    state = checkout / ".schemii"
    tls = state / "tls"
    secrets = primary / ".schemii/secrets"
    shared = checkout.parent / "shared-git"
    assert (state / "start.lock").is_file()
    expected = {
        "SCHEMII_STACK_PROJECT": "schemii-test",
        "SCHEMII_STACK_TRUSTED_ORIGINS": CANONICAL_ORIGINS,
        "SCHEMII_TEST_APP_PORT": "8001",
        "SCHEMII_TEST_TLS_CERTIFICATE": str(tls / "localhost.crt"),
        "SCHEMII_TEST_TLS_PRIVATE_KEY": str(tls / "localhost.key"),
        "SCHEMII_TLS_READER_GID": str((tls / "localhost.key").stat().st_gid),
        "SCHEMII_SECRET_READER_GID": str((secrets / "metadata_encryption_key").stat().st_gid),
        "SCHEMII_METADATA_BOOTSTRAP_PASSWORD_SECRET_FILE": str(secrets / "metadata_password"),
        "SCHEMII_METADATA_APP_PASSWORD_SECRET_FILE": str(secrets / "metadata_app_password"),
        "SCHEMII_METADATA_ENCRYPTION_KEY_SECRET_FILE": str(secrets / "metadata_encryption_key"),
        "SCHEMII_DEMO_ADMIN_PASSWORD_SECRET_FILE": str(secrets / "demo_admin_password"),
        "SCHEMII_DEMO_TARGET_PASSWORD_SECRET_FILE": str(secrets / "demo_target_password"),
        "SCHEMII_OPENCODE_PASSWORD_SECRET_FILE": str(secrets / "opencode_password"),
        "SCHEMII_ACCOUNT_SETUP_TOKEN_SECRET_FILE": str(secrets / "account_setup_token"),
        "SCHEMII_TEST_POSTGRES_DB": "schemii_test",
        "SCHEMII_TEST_POSTGRES_USER": "schemii",
        "SCHEMII_METADATA_APP_USER": "schemii_metadata_app",
        "SCHEMII_RESET_MIGRATION_DEMO": "0",
        "SCHEMII_DEMO_SCENARIO": "baseline",
        "SCHEMII_DEMO_SOURCE_REVISION": "unknown+dirty",
        "SCHEMII_SOURCE_COMMIT": "unknown",
        "SCHEMII_QA_STATE_DIRECTORY": str(state / "testing"),
    }
    defaults = {
        "SCHEMII_LOG_MAX_SIZE": "10m", "SCHEMII_LOG_MAX_FILES": "3",
        "SCHEMII_APP_MEMORY": "2g", "SCHEMII_APP_CPUS": "2.0", "SCHEMII_APP_PIDS": "256",
        "SCHEMII_INGRESS_MEMORY": "128m", "SCHEMII_INGRESS_CPUS": "0.5", "SCHEMII_INGRESS_PIDS": "64",
        "SCHEMII_METADATA_MEMORY": "1g", "SCHEMII_METADATA_CPUS": "1.0", "SCHEMII_METADATA_PIDS": "256",
        "SCHEMII_DEMO_MEMORY": "2g", "SCHEMII_DEMO_CPUS": "2.0", "SCHEMII_DEMO_PIDS": "256",
        "SCHEMII_TARGET_EGRESS_MODE": "internal-only",
        "SCHEMII_ALLOWED_TARGET_HOSTS": "demo-postgres,postgres",
        "SCHEMER_PREVIEW_ROWS": "10000", "SCHEMER_PREVIEW_BYTES": "8388608",
        "SCHEMER_DASHBOARD_PREVIEW_ROWS": "50000", "SCHEMER_DASHBOARD_PREVIEW_BYTES": "33554432",
        "SCHEMER_STREAM_SECONDS": "120", "SCHEMER_EXPORT_SECONDS": "900",
    }
    assert {(name, default) for name, default in inputs if name not in expected} == set(defaults.items())
    for command in (commands[2], commands[-2]):  # build and up
        assert command["locks"] == [str(shared / "qa-deployment.lock"), str(shared / "qa-startup.lock")]
        env = command["env"]
        assert env == expected
        rendered = expression.sub(lambda match: env.get(match[1]) or match[2], source)
        assert "${" not in rendered
        assert rendered.startswith("name: schemii-test\n")
        assert f"      SCHEMII_TRUSTED_ORIGINS: {CANONICAL_ORIGINS}\n" in rendered
        assert '      - "127.0.0.1:8001:8443"\n' in rendered
        assert "host=metadata-postgres port=5432 dbname=schemii_test user=schemii_metadata_app" in rendered


@pytest.fixture
def snapshot_launcher(port_launcher):
    yield from _sqlite_launcher(port_launcher)


def _sqlite_launcher(port_launcher):
    """A separate mock runner path for operator actions, never a real mount."""
    import sqlite3
    from contextlib import closing

    primary, checkout, log, environment = port_launcher
    for helper in (
        "sqlite-snapshots.sh", "sqlite-snapshots.py", "sqlite_storage.py", "compose.snapshots.yaml",
        "sqlite-writable.sh", "sqlite-writable.py", "compose.writable.yaml",
    ):
        shutil.copy2(ROOT / "dev" / helper, checkout / "dev" / helper)
    for source_file in (
        "src/schemii/__init__.py", "src/schemii/common/__init__.py",
        "src/schemii/common/sqlite/__init__.py", "src/schemii/common/sqlite/writable.py",
    ):
        (checkout / source_file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / source_file, checkout / source_file)
    mock = checkout.parent / "mock-bin/docker"
    mock.write_text(mock.read_text() + """
case "$*" in
    *label=org.schemii.sqlite-writable=enabled*)
        printf '%s' "$FAKE_WRITABLE_CONTAINER"
        exit "${FAKE_WRITABLE_CHECK:-0}" ;;
    *label=org.schemii.sqlite-snapshots=enabled*) printf '%s' "$FAKE_SNAPSHOT_CONTAINER" ;;
    *' run --rm --no-deps -T schemii python -')
        case "$(cat)" in
            *schemii.common.sqlite.writable*)
                printf 'writable=%s|gid=%s|pin=%s\\n' "$SCHEMII_WRITABLE_DIRECTORY" "$SCHEMII_WRITABLE_GID" "$SCHEMII_SQLITE_WRITABLE_PIN" >> "$COMMAND_LOG"
                if [ -n "$FAKE_CHANGE" ]; then
                    mv -- "$FAKE_CHANGE" "$FAKE_CHANGE.old"
                    cp -p -- "$FAKE_CHANGE.old" "$FAKE_CHANGE"
                fi
                exit "${FAKE_WRITABLE_PROBE:-0}" ;;
        esac
        printf 'mounted=%s|gid=%s\\n' "$SCHEMII_SNAPSHOT_DIRECTORY" "$SCHEMII_SNAPSHOT_READER_GID" >> "$COMMAND_LOG"
        exit "${FAKE_PROBE_STATUS:-0}" ;;
esac
""")
    source = primary.parent / "snapshot source.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE example (id INTEGER)")
    environment.update(
        SCHEMII_SNAPSHOT_DIRECTORY=str(source.parent),
        SCHEMII_SNAPSHOT_READER_GID="1",
        SCHEMII_PRIMARY_WORKTREE_ROOT=str(checkout),
    )
    yield primary, checkout, log, environment, str(source)
    # The helper seals published sets read-only. Let pytest clean up this
    # fixture's directories without traversing any symbolic links.
    for _, _, _, fd in os.fwalk(primary, follow_symlinks=False):
        os.fchmod(fd, 0o700)


@pytest.mark.parametrize("named", [False, True])
def test_snapshot_actions_are_offline_and_mount_requires_explicit_start(snapshot_launcher, named):
    primary, checkout, log, env, source = snapshot_launcher
    selector = ("--name", "alpha") if named else ()
    if named:
        (primary / ".schemii/isolated/alpha").mkdir(parents=True)
    else:
        env["SCHEMII_SECRET_DIRECTORY"] = str(checkout / ".schemii/secrets")
    added = _run_mocked_launcher(checkout, env, *selector, "--snapshot-add", source, "Demo")
    assert added.returncode == 0, added.stderr
    key = added.stdout.split("Published ")[1].split()[0]
    assert " build " not in log.read_text() and " up " not in log.read_text()
    assert source not in added.stdout + added.stderr + log.read_text()
    before_list = log.read_bytes()
    listed = _run_mocked_launcher(checkout, env, *selector, "--snapshot-list")
    assert listed.returncode == 0 and key in listed.stdout
    assert log.read_bytes() == before_list
    assert not (checkout / ".schemii/sqlite-snapshots").exists()
    root, = (primary / ".schemii/sqlite-snapshots").rglob("manifest.json")
    if named:
        assert root.parent.parent.name.startswith("alpha-")
    else:
        assert root.parent.parent.name == "canonical"
    enabled = _run_mocked_launcher(checkout, env, *selector, "--sqlite-snapshots")
    assert enabled.returncode == 0, enabled.stderr
    commands = log.read_text()
    assert f"--file {checkout}/dev/compose.snapshots.yaml" in commands
    assert f"mounted={root.parent}|gid={root.stat().st_gid}" in commands
    assert commands.index(" build ") < commands.index(" run --rm --no-deps ") < commands.index(" rm --stop ")
    refused = _run_mocked_launcher(
        checkout, {**env, "FAKE_SNAPSHOT_CONTAINER": "active"}, *selector, "--snapshot-retire", key,
    )
    assert refused.returncode != 0 and "disable snapshots" in refused.stderr
    assert (root.parent / f"{key}.1.sqlite3").is_file()
    log.write_text("")
    ordinary = _run_mocked_launcher(checkout, env, *selector)
    assert ordinary.returncode == 0, ordinary.stderr
    assert "compose.snapshots.yaml" not in log.read_text()
    assert " run --rm --no-deps " not in log.read_text()
    if named:
        destroyed = _run_mocked_launcher(checkout, env, *selector, "--stop", "--destroy-data", "--yes")
        assert destroyed.returncode == 0, destroyed.stderr
        assert not (primary / ".schemii/isolated/alpha").exists()
        assert (root.parent / f"{key}.1.sqlite3").is_file()


def test_snapshot_probe_failure_keeps_existing_application(snapshot_launcher):
    _, checkout, log, env, source = snapshot_launcher
    result = _run_mocked_launcher(checkout, env, "--snapshot-add", source, "Fixture")
    assert result.returncode == 0, result.stderr
    result = _run_mocked_launcher(checkout, {**env, "FAKE_PROBE_STATUS": "1"}, "--sqlite-snapshots")
    assert result.returncode != 0 and "SQLite image preflight failed" in result.stderr
    assert " run --rm --no-deps " in log.read_text()
    assert " rm --stop " not in log.read_text() and " up --detach " not in log.read_text()


@pytest.mark.parametrize("args", [
    ("--sqlite-snapshots", "--port", "auto"),
    ("--snapshot-list", "--port", "8123"),
    ("--sqlite-snapshots", "--demo"),
    ("--snapshot-retire",),
    ("--snapshot-list", "--name", "unknown"),
])
def test_snapshot_selector_errors_precede_runtime(port_launcher, args):
    _, checkout, log, env = port_launcher
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode and not log.exists()


@pytest.fixture
def writable_launcher():
    from tempfile import TemporaryDirectory

    state = ROOT / ".schemii"
    state.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=state) as directory:
        yield from _sqlite_launcher(_port_launcher(Path(directory)))


@pytest.mark.parametrize("named", [False, True])
def test_writable_start_coexists_with_snapshots_and_is_off_by_default(writable_launcher, named):
    primary, checkout, log, env, source = writable_launcher
    selector = ("--name", "alpha") if named else ()
    if named:
        (primary / ".schemii/isolated/alpha").mkdir(parents=True)
    env.update(
        SCHEMII_SECRET_DIRECTORY=str(checkout / ".schemii/secrets"),
        SCHEMII_WRITABLE_DIRECTORY=str(checkout),
        SCHEMII_WRITABLE_GID="1",
        SCHEMII_SQLITE_WRITABLE_PIN="untrusted",
    )
    added = _run_mocked_launcher(checkout, env, *selector, "--writable-add", source, "Demo")
    assert added.returncode == 0, added.stderr
    key = added.stdout.split("Published ")[1].strip()
    assert source not in log.read_text() + added.stdout + added.stderr
    assert " build " not in log.read_text() and " up " not in log.read_text()
    before = log.read_bytes()
    listed = _run_mocked_launcher(checkout, env, *selector, "--writable-list")
    assert listed.returncode == 0 and key in listed.stdout and log.read_bytes() == before
    snapshot = _run_mocked_launcher(checkout, env, *selector, "--snapshot-add", source, "Demo")
    assert snapshot.returncode == 0, snapshot.stderr
    root, = (primary / ".schemii/sqlite-writable").rglob("active")
    working = root / key / "database.sqlite3"
    assert not working.samefile(source)
    first = working.stat()
    for flags in (("--sqlite-snapshots", "--sqlite-writable"), ("--sqlite-writable",)):
        log.write_text("")
        started = _run_mocked_launcher(checkout, env, *selector, *flags)
        assert started.returncode == 0, started.stderr
        lines = log.read_text()
        assert f"--file {checkout}/dev/compose.writable.yaml" in lines
        assert ("compose.snapshots.yaml" in lines) == (len(flags) == 2)
        assert f"writable={root}|gid={root.stat().st_gid}|pin=" in lines
        assert "pin=untrusted" not in lines
        assert lines.count(" run --rm --no-deps ") == len(flags)
        assert lines.index(" build ") < lines.index("writable=") < lines.index(" rm --stop ")
        assert os.path.samestat(first, working.stat())

    for state in ({"FAKE_WRITABLE_CONTAINER": "active"}, {"FAKE_WRITABLE_CHECK": "1"}):
        for args in (("--writable-add", source, "Other"), ("--writable-retire", key)):
            blocked = _run_mocked_launcher(checkout, {**env, **state}, *selector, *args)
            assert blocked.returncode and "writable" in blocked.stderr
            assert os.path.samestat(first, working.stat())
    log.write_text("")
    ordinary = _run_mocked_launcher(checkout, env, *selector)
    assert ordinary.returncode == 0, ordinary.stderr
    assert "compose.writable.yaml" not in log.read_text() and " run --rm " not in log.read_text()
    if named:
        destroyed = _run_mocked_launcher(checkout, env, *selector, "--stop", "--destroy-data", "--yes")
        assert destroyed.returncode == 0, destroyed.stderr
        assert not (primary / ".schemii/isolated/alpha").exists()
        assert os.path.samestat(first, working.stat())
    else:
        retired = _run_mocked_launcher(checkout, env, "--writable-retire", key)
        assert retired.returncode == 0 and "Retired " + key in retired.stdout
        assert os.path.samestat(first, (root.parent / "retired" / key / working.name).stat())


@pytest.mark.parametrize("failure", ["preflight", "replacement"])
def test_writable_probe_failure_keeps_running_deployment(writable_launcher, failure):
    primary, checkout, log, env, source = writable_launcher
    added = _run_mocked_launcher(checkout, env, "--writable-add", source, "Fixture")
    assert added.returncode == 0, added.stderr
    working, = (primary / ".schemii/sqlite-writable").rglob("database.sqlite3")
    if failure == "preflight":
        env["FAKE_WRITABLE_PROBE"] = "1"
    else:
        env["FAKE_CHANGE"] = str(working)
    result = _run_mocked_launcher(checkout, env, "--sqlite-writable")
    assert result.returncode != 0 and "writable" in result.stderr
    assert " run --rm --no-deps " in log.read_text()
    assert " rm --stop " not in log.read_text() and " up --detach " not in log.read_text()


@pytest.mark.parametrize("args", [
    ("--sqlite-writable", "--port", "auto"),
    ("--writable-list", "--port", "8123"),
    ("--sqlite-writable", "--demo"),
    ("--sqlite-writable", "--writable-list"),
    ("--writable-add", "only-path"),
    ("--writable-retire",),
    ("--writable-list", "--name", "unknown"),
])
def test_writable_selector_errors_precede_runtime(port_launcher, args):
    _, checkout, log, env = port_launcher
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode and not log.exists()


@pytest.mark.parametrize("alias", ["seed", "working", "ordinary", "secrets", "tls", "qa"])
def test_writable_storage_is_never_a_launcher_state_destination(writable_launcher, alias):
    primary, checkout, log, env, source = writable_launcher
    added = _run_mocked_launcher(checkout, env, "--writable-add", source, "Demo")
    assert added.returncode == 0, added.stderr
    working, = (primary / ".schemii/sqlite-writable").rglob("database.sqlite3")
    original = working.read_bytes()
    if alias == "seed":
        env["SCHEMII_LAUNCH_LOCK_FILE"] = source
        args = ("--writable-add", source, "Copy")
    elif alias in ("working", "ordinary"):
        env["SCHEMII_LAUNCH_LOCK_FILE"] = str(working)
        args = ("--writable-list",) if alias == "working" else ()
    else:
        override = primary / "alias"
        override.symlink_to(working.parent, target_is_directory=True)
        key = {"secrets": "SCHEMII_SECRET_DIRECTORY", "tls": "SCHEMII_TLS_DIRECTORY", "qa": "SCHEMII_QA_STATE_DIRECTORY"}[alias]
        env[key] = str(override)
        args = ("--sqlite-writable",)
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode
    assert Path(source).read_bytes() == working.read_bytes() == original
    assert set(working.parent.iterdir()) == {working}
    assert stat.S_IMODE(working.parent.stat().st_mode) == 0o3770
    assert " build " not in log.read_text()
