"""Offline checks for the isolated instance registry and lifecycle boundary."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
from pathlib import Path
import shutil
import stat

import pytest

from test_startup import _run_mocked_launcher, port_launcher as _port_launcher

port_launcher = _port_launcher


def state_root(primary: Path) -> Path:
    return primary / ".schemii/isolated"


def record(primary: Path, port: int, name: str) -> Path:
    state = state_root(primary) / f"schemii-test-p{port}"
    state.mkdir(parents=True)
    (state / "instance-name").write_text(f"{name}\n")
    return state


def test_auto_ports_skip_host_listeners_and_keep_name_assignments(port_launcher):
    primary, checkout, log, env = port_launcher
    (primary.parent / "mock-bin/ss").write_text(
        '#!/bin/sh\ncase "$*" in *:8100) echo "occupied";; esac\n'
    )
    record(primary, 8101, "-")
    for name, port in [("alpha", 8102), ("beta", 8103), ("alpha", 8102)]:
        result = _run_mocked_launcher(checkout, env, "--port", "auto", "--name", name)
        assert result.returncode == 0, result.stderr
        assert f"https://localhost:{port}/" in result.stdout
        state = state_root(primary) / f"schemii-test-p{port}"
        assert (state / "instance-name").read_text().strip() == name
        assert (state / "start.lock").is_file()
        assert (state / "tls/localhost.crt").is_file()
    result = _run_mocked_launcher(checkout, env, "--port", "auto")
    assert result.returncode == 0, result.stderr
    assert "https://localhost:8104/" in result.stdout
    for port in (8102, 8103, 8104):
        project = f"schemii-test-p{port}"
        assert f"--project-name {project} " in log.read_text()
        assert f"trusted=https://localhost:{port}|" in log.read_text()
        assert f"{state_root(primary)}/{project}/secrets/metadata_password" in log.read_text()


def test_concurrent_auto_starts_reserve_distinct_ports(port_launcher):
    primary, checkout, _, env = port_launcher
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = [workers.submit(_run_mocked_launcher, checkout, env, "--port", "auto") for _ in range(2)]
        for start in pending:
            result = start.result()
            assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in state_root(primary).iterdir()) == [
        "schemii-test-p8100", "schemii-test-p8101",
    ]


@pytest.mark.parametrize(("args", "error"), [
    (("--port", "8113", "--name", "alpha"), "already registered on port 8112"),
    (("--port", "8112", "--name", "beta"), "already registered to alpha"),
    (("--port", "8114", "--name", "beta"), "already registered to an unnamed instance"),
    (("--port", "8001", "--name", "beta"), "non-canonical port"),
    (("--name", "Bad"), "lowercase label"),
    (("--stop",), "non-canonical port"),
    (("--stop", "--port", "8001"), "non-canonical port"),
    (("--stop", "--port", "8115"), "no recorded instance"),
    (("--stop", "--port", "auto"), "explicit instance"),
    (("--stop", "--name", "unknown"), "select a recorded instance"),
    (("--stop", "--port", "8112", "--destroy-data"), "must be used together"),
    (("--stop", "--port", "8112", "--yes"), "must be used together"),
    (("--port", "8112", "--destroy-data", "--yes"), "must be used together"),
    (("--list", "--port", "8112"), "takes no instance selector"),
])
def test_invalid_or_conflicting_selectors_fail_before_docker(port_launcher, args, error):
    primary, checkout, log, env = port_launcher
    record(primary, 8112, "alpha")
    legacy = state_root(primary) / "schemii-test-p8114"
    legacy.mkdir()
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode != 0
    assert error in result.stderr
    assert not log.exists()


def test_ambiguous_registry_refuses_stop_before_docker(port_launcher):
    primary, checkout, log, env = port_launcher
    record(primary, 8112, "alpha")
    record(primary, 8113, "alpha")
    result = _run_mocked_launcher(checkout, env, "--stop", "--name", "alpha")
    assert result.returncode != 0
    assert "ambiguous isolated instance name" in result.stderr
    assert not log.exists()


@pytest.mark.parametrize("reachable", [True, False])
def test_list_is_read_only_and_reports_docker_status_when_available(port_launcher, reachable):
    primary, checkout, log, env = port_launcher
    one = record(primary, 8112, "alpha")
    two = record(primary, 8113, "beta")
    fake = primary.parent / "mock-bin/docker"
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n'
        'case "$1 $2" in "ps --all") ;; *) exit 97;; esac\n'
        + ('printf "%s\\n" "schemii-test-p8112 ingress running" '
           '"schemii-test-p8114 metadata-postgres running" "schemii-test ingress running"\n'
           if reachable else 'exit 97\n')
    )
    result = _run_mocked_launcher(checkout, env, "--list")
    assert result.returncode == 0, result.stderr
    assert "canonical (8001), not managed here" in result.stdout
    assert f"alpha\t8112\tschemii-test-p8112\thttps://localhost:8112\t{one}" in result.stdout
    assert f"beta\t8113\tschemii-test-p8113\thttps://localhost:8113\t{two}" in result.stdout
    assert log.read_text().count("\n") == 1
    assert log.read_text().startswith("ps --all ")
    assert sorted(state_root(primary).rglob("*")) == [one, one / "instance-name", two, two / "instance-name"]
    if reachable:
        assert f"{one}\trunning" in result.stdout
        assert f"{two}\tstopped" in result.stdout
        assert f"{state_root(primary)}/schemii-test-p8114\tno ingress" in result.stdout
    else:
        assert result.stdout.count("docker status unknown") == 2


@pytest.mark.parametrize("selector", [("--name", "alpha"), ("--port", "8112")])
def test_stop_and_logs_use_the_registered_project(port_launcher, selector):
    primary, checkout, log, env = port_launcher
    state = record(primary, 8112, "alpha")
    record(primary, 8113, "beta")
    result = _run_mocked_launcher(checkout, env, "--stop", *selector)
    assert result.returncode == 0, result.stderr
    result = _run_mocked_launcher(checkout, env, "--logs", "ingress", *selector)
    assert result.returncode == 0, result.stderr
    commands = log.read_text()
    assert "--project-name schemii-test-p8112 " in commands
    assert "--profile ai-prototype-runtime rm --stop --force|" in commands
    assert "logs --no-color --tail 200 ingress" in commands
    assert all(word not in commands for word in ("--volumes", "volume rm", "schemii-test-p8113", "--project-name schemii-test "))
    assert (state / "instance-name").is_file()
    assert not (state / "tls").exists()


@pytest.mark.parametrize("wrong_owner", [False, True])
def test_destroy_checks_actual_labels_and_only_removes_own_volumes(port_launcher, wrong_owner):
    primary, checkout, log, env = port_launcher
    state = record(primary, 8112, "alpha")
    project = state.name
    owner = "schemii-test" if wrong_owner else project
    fake = primary.parent / "mock-bin/docker"
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n'
        'case "$1 $2" in\n'
        '  "compose version"|"info "|"compose --project-name"|"volume rm") exit 0;;\n'
        '  "volume ls") volume=${4#name=^}; printf "%s\\n" "${volume%?}";;\n'
        f'  "volume inspect") printf "%s/%s\\n" "{owner}" "${{5#*_}}";;\n'
        '  *) exit 97;;\nesac\n'
    )
    result = _run_mocked_launcher(checkout, env, "--stop", "--name", "alpha", "--destroy-data", "--yes")
    commands = log.read_text().splitlines()
    if wrong_owner:
        assert result.returncode != 0
        assert "ownership labels do not match" in result.stderr
        assert not any(line.startswith("volume rm") or " rm --stop " in line for line in commands)
    else:
        assert result.returncode == 0, result.stderr
        assert [line for line in commands if line.startswith("volume rm")] == [
            f"volume rm {project}_schemii-test-postgres",
            f"volume rm {project}_schemii-test-demo-postgres",
        ]
        assert (state / "instance-name").is_file()


def test_resource_guard_warns_and_only_caps_new_registrations(port_launcher):
    primary, checkout, log, env = port_launcher
    record(primary, 8110, "-")
    record(primary, 8111, "-")
    result = _run_mocked_launcher(checkout, env, "--port", "8112")
    assert result.returncode == 0, result.stderr
    assert "3 isolated instances are recorded" in result.stderr
    assert "app 2/2g" in result.stderr and "Pi 1/512m" in result.stderr
    env["SCHEMII_MAX_INSTANCES"] = "3"
    log.unlink()
    result = _run_mocked_launcher(checkout, env, "--port", "8113")
    assert result.returncode != 0
    assert "would exceed SCHEMII_MAX_INSTANCES=3" in result.stderr
    assert not log.exists()
    assert not (state_root(primary) / "schemii-test-p8113").exists()
    result = _run_mocked_launcher(checkout, env, "--port", "8112")
    assert result.returncode == 0, result.stderr


def setup_token_file(state: Path) -> Path:
    return state / "secrets/account_setup_token"


def test_setup_token_generated_once_per_instance_and_kept_on_refresh(port_launcher):
    primary, checkout, _, env = port_launcher
    fake_openssl = primary.parent / "mock-bin/openssl"
    fake_openssl.write_text(
        '#!/bin/sh\n'
        'if [ "$*" = "rand -hex 32" ]; then\n'
        '  count=$(cat "$TOKEN_COUNTER" 2>/dev/null || echo 0)\n'
        '  count=$((count + 1)); echo "$count" > "$TOKEN_COUNTER"\n'
        '  printf "%064x\\n" "$count"\n'
        'else exec "$REAL_OPENSSL" "$@"; fi\n'
    )
    fake_openssl.chmod(0o755)
    counter = primary.parent / "token-counter"
    env.update(TOKEN_COUNTER=str(counter), REAL_OPENSSL=shutil.which("openssl"))
    args = ("--port", "8112")
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode == 0, result.stderr
    state = state_root(primary) / "schemii-test-p8112"
    token = setup_token_file(state)
    initial = token.stat()
    contents = token.read_text()  # Deterministic synthetic OpenSSL output.
    assert len(contents) == 65 and contents not in result.stdout + result.stderr
    assert str(token) in result.stdout and "--show-setup-token" in result.stdout
    assert stat.S_IMODE(initial.st_mode) == 0o640
    assert initial.st_gid == (state / "secrets/metadata_encryption_key").stat().st_gid
    for directory in (state_root(primary).parent, state_root(primary), state):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(token.parent.stat().st_mode) == 0o750
    count = counter.read_text()

    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode == 0, result.stderr
    assert token.read_text() == contents and counter.read_text() == count
    assert (token.stat().st_ino, token.stat().st_mtime_ns) == (initial.st_ino, initial.st_mtime_ns)

    result = _run_mocked_launcher(checkout, env, "--port", "8113")
    assert result.returncode == 0, result.stderr
    other = setup_token_file(state_root(primary) / "schemii-test-p8113")
    assert other.read_text() != contents
    assert token.read_text() == contents


@pytest.mark.parametrize("selector", [("--name", "alpha"), ("--port", "8112")])
def test_show_setup_token_is_stdout_only_and_takes_no_locks(port_launcher, selector):
    primary, checkout, log, env = port_launcher
    state = record(primary, 8112, "alpha")
    file = setup_token_file(state)
    file.parent.mkdir()
    value = "a" * 64 + "\n"
    file.write_text(value)
    # A failing flock asserts that showing the saved token takes neither lock.
    fake_flock = primary.parent / "mock-bin/flock"
    fake_flock.write_text("#!/bin/sh\nexit 97\n")
    fake_flock.chmod(0o755)
    result = _run_mocked_launcher(checkout, env, *selector, "--show-setup-token")
    assert result.returncode == 0, result.stderr
    assert result.stdout == value
    assert value.strip() not in result.stderr and "first-admin" in result.stderr
    assert not log.exists()
    assert not (state / "start.lock").exists()


@pytest.mark.parametrize("action", ["--show-setup-token", "--rotate-setup-token"])
@pytest.mark.parametrize(("selector", "error"), [
    ((), "explicit instance"),
    (("--port", "8001"), "port 8001 is canonical"),
    (("--port", "8113"), "start the instance first"),
    (("--name", "unknown"), "start the instance first"),
    (("--name", "alpha"), "start the instance first"),
])
def test_setup_token_action_refusals(port_launcher, action, selector, error):
    primary, checkout, log, env = port_launcher
    record(primary, 8112, "alpha")
    result = _run_mocked_launcher(checkout, env, *selector, action)
    assert result.returncode != 0
    assert result.stdout == "" and error in result.stderr
    assert not log.exists()


@pytest.mark.parametrize("contents", ["not-a-token\n", "a" * 64, "b" * 64 + "\nextra\n"])
def test_show_rejects_invalid_saved_file(port_launcher, contents):
    primary, checkout, log, env = port_launcher
    file = setup_token_file(record(primary, 8112, "alpha"))
    file.parent.mkdir()
    file.write_text(contents)
    result = _run_mocked_launcher(checkout, env, "--port", "8112", "--show-setup-token")
    assert result.returncode != 0 and result.stdout == ""
    assert "start the instance first" in result.stderr and contents.strip() not in result.stderr
    assert not log.exists()


def test_rotation_replaces_only_the_selected_token_under_the_launch_lock(port_launcher):
    primary, checkout, log, env = port_launcher
    state = record(primary, 8112, "alpha")
    file = setup_token_file(state)
    other = setup_token_file(record(primary, 8113, "beta"))
    for target in (file, other):
        target.parent.mkdir()
        target.write_text("a" * 64 + "\n")
    group_reference = file.parent / "metadata_encryption_key"
    group_reference.touch()
    fake_openssl = primary.parent / "mock-bin/openssl"
    new_token = "b" * 64 + "\n"
    fake_openssl.write_text(f"#!/bin/sh\n[ \"$*\" = 'rand -hex 32' ] || exit 97\nprintf '%s\\n' '{new_token.strip()}'\n")
    fake_openssl.chmod(0o755)
    args = ("--port", "8112", "--rotate-setup-token")
    with (state / "start.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = _run_mocked_launcher(checkout, env, *args)
        assert result.returncode != 0 and "lifecycle operation is already running" in result.stderr
        assert file.read_text() == "a" * 64 + "\n"
    inode = file.stat().st_ino
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode == 0, result.stderr
    assert new_token.strip() not in result.stdout + result.stderr
    assert "./start.sh --port 8112" in result.stdout and "inert" in result.stdout
    assert file.read_text() == new_token and file.stat().st_ino != inode
    assert stat.S_IMODE(file.stat().st_mode) == 0o640
    assert file.stat().st_gid == group_reference.stat().st_gid
    assert other.read_text() == "a" * 64 + "\n"
    assert not log.exists()
