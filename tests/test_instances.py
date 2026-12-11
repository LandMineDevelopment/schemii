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
    state = state_root(primary) / name
    state.mkdir(parents=True)
    (state / "last-port").write_text(f"{port}\n")
    return state


def test_auto_names_are_persisted_and_unique_even_when_port_is_reused(port_launcher):
    primary, checkout, _, env = port_launcher
    for name in ("inst-1", "inst-2"):
        result = _run_mocked_launcher(checkout, env, "--port", "8123")
        assert result.returncode == 0, result.stderr
        assert f"Instance name: {name} — use --name {name}" in result.stdout
        assert (state_root(primary) / name / "last-port").read_text() == "8123\n"


def test_auto_skips_listener_and_running_port_but_reuses_stopped_port(port_launcher):
    primary, checkout, _, env = port_launcher
    (primary.parent / "mock-bin/ss").write_text(
        '#!/bin/sh\ncase "$*" in *:8100) echo "occupied";; esac\n'
    )
    record(primary, 8102, "stopped")
    env["FAKE_RUNNING_ROWS"] = "schemii-test-running ingress 127.0.0.1:8101->8443/tcp"
    result = _run_mocked_launcher(checkout, env, "--name", "alpha", "--port", "auto")
    assert result.returncode == 0, result.stderr
    assert "https://localhost:8102/" in result.stdout


def test_only_automatic_port_selection_requires_working_ss(port_launcher):
    primary, checkout, _, env = port_launcher
    (primary.parent / "mock-bin/ss").write_text("#!/bin/sh\nexit 1\n")
    args = ("--name", "review", "--port")
    result = _run_mocked_launcher(checkout, env, *args, "auto")
    assert result.returncode != 0 and "specify a numeric port" in result.stderr
    result = _run_mocked_launcher(checkout, env, *args, "8123")
    assert result.returncode == 0, result.stderr
    assert (state_root(primary) / "review/last-port").read_text() == "8123\n"


def test_concurrent_auto_starts_reserve_distinct_ports_until_publish(port_launcher):
    primary, checkout, _, env = port_launcher
    env["FAKE_RUNNING_FILE"] = str(primary.parent / "running")
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = [workers.submit(_run_mocked_launcher, checkout, env, "--port", "auto") for _ in range(2)]
        for start in pending:
            result = start.result()
            assert result.returncode == 0, result.stderr
    assert sorted(path.read_text() for path in state_root(primary).glob("*/last-port")) == [
        "8100\n", "8101\n",
    ]


def test_named_restart_moves_stopped_instance_and_updates_only_runtime_port(port_launcher):
    primary, checkout, log, env = port_launcher
    result = _run_mocked_launcher(checkout, env, "--name", "review", "--port", "8112")
    assert result.returncode == 0, result.stderr
    state = state_root(primary) / "review"
    token = setup_token_file(state).stat()
    cert = (state / "tls/localhost.crt").stat()
    result = _run_mocked_launcher(checkout, env, "--name", "review", "--stop")
    assert result.returncode == 0, result.stderr
    result = _run_mocked_launcher(checkout, env, "--name", "review", "--port", "9000")
    assert result.returncode == 0, result.stderr
    assert "https://localhost:9000/" in result.stdout
    assert (state / "last-port").read_text() == "9000\n"
    assert setup_token_file(state).stat().st_ino == token.st_ino
    assert (state / "tls/localhost.crt").stat().st_ino == cert.st_ino
    result = _run_mocked_launcher(checkout, env, "--name", "review")
    assert result.returncode == 0, result.stderr
    assert "https://localhost:9000/" in result.stdout
    commands = log.read_text()
    for port in (8112, 9000):
        assert f"port={port}|project=schemii-test-review|trusted=https://localhost:{port}|" in commands
    assert f"secret-files={state}/secrets/metadata_password" in commands


def test_named_restart_auto_picks_when_last_port_is_claimed(port_launcher):
    primary, checkout, _, env = port_launcher
    record(primary, 8112, "review")
    env["FAKE_RUNNING_ROWS"] = "schemii-test-other ingress 127.0.0.1:8112->8443/tcp"
    result = _run_mocked_launcher(checkout, env, "--name", "review")
    assert result.returncode == 0, result.stderr
    assert "https://localhost:8100/" in result.stdout


def test_new_registration_refuses_existing_project_resources(port_launcher):
    primary, checkout, log, env = port_launcher
    env["FAKE_EXISTING_VOLUMES"] = "schemii-test-review_schemii-test-postgres"
    result = _run_mocked_launcher(checkout, env, "--name", "review", "--port", "8112")
    assert result.returncode != 0 and "already has Docker resources" in result.stderr
    assert not (state_root(primary) / "review").exists()
    assert " build " not in log.read_text()


@pytest.mark.parametrize(("name", "port", "error"), [
    ("other", "8112", "already in use"),
    ("review", "9000", "is running; stop it"),
    ("review", "8001", "reserved for the canonical stack"),
])
def test_refuses_running_collision_moving_running_instance_and_canonical_port(port_launcher, name, port, error):
    primary, checkout, log, env = port_launcher
    record(primary, 8112, "review")
    env["FAKE_RUNNING_ROWS"] = "schemii-test-review ingress 127.0.0.1:8112->8443/tcp"
    result = _run_mocked_launcher(checkout, env, "--name", name, "--port", port)
    assert result.returncode != 0 and error in result.stderr
    assert not log.exists() or " build " not in log.read_text()


@pytest.mark.parametrize(("args", "error"), [
    (("--name", "Bad"), "lowercase label"),
    (("--stop",), "explicit instance"),
    (("--stop", "--port", "8112"), "takes no --port"),
    (("--stop", "--name", "unknown"), "no recorded instance"),
    (("--logs", "ingress", "--port", "8112"), "explicit instance"),
    (("--stop", "--name", "alpha", "--destroy-data"), "must be used together"),
    (("--stop", "--name", "alpha", "--yes"), "must be used together"),
    (("--name", "alpha", "--destroy-data", "--yes"), "must be used together"),
    (("--list", "--port", "8112"), "takes no instance selector"),
])
def test_invalid_selectors_fail_before_docker(port_launcher, args, error):
    primary, checkout, log, env = port_launcher
    record(primary, 8112, "alpha")
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode != 0 and error in result.stderr
    assert not log.exists()


@pytest.mark.parametrize("reachable", [True, False])
def test_list_is_read_only_reports_last_port_and_status(port_launcher, reachable):
    primary, checkout, log, env = port_launcher
    one = record(primary, 8112, "alpha")
    two = record(primary, 8112, "beta")
    fake = primary.parent / "mock-bin/docker"
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n'
        'case "$1 $2" in "ps --filter") ;; *) exit 97;; esac\n'
        + ('printf "%s\\n" "schemii-test-alpha" "schemii-test"\n' if reachable else 'exit 97\n')
    )
    result = _run_mocked_launcher(checkout, env, "--list")
    assert result.returncode == 0, result.stderr
    assert "canonical (8001), not managed here" in result.stdout
    assert "NAME\tLAST PORT" in result.stdout
    for name, state in [("alpha", one), ("beta", two)]:
        assert f"{name}\t8112\tschemii-test-{name}\thttps://localhost:8112\t{state}" in result.stdout
    assert log.read_text().count("\n") == 1 and log.read_text().startswith("ps --filter ")
    assert sorted(state_root(primary).rglob("*")) == [one, one / "last-port", two, two / "last-port"]
    if reachable:
        assert f"{one}\trunning" in result.stdout
        assert f"{two}\tstopped" in result.stdout
    else:
        assert result.stdout.count("docker status unknown") == 2


def test_stop_and_logs_are_name_scoped_even_when_last_ports_match(port_launcher):
    primary, checkout, log, env = port_launcher
    state = record(primary, 8112, "alpha")
    record(primary, 8112, "beta")
    for args in [("--stop",), ("--logs", "ingress")]:
        result = _run_mocked_launcher(checkout, env, "--name", "alpha", *args)
        assert result.returncode == 0, result.stderr
        if args == ("--stop",):
            assert f"state retained at {state}" in result.stdout
    commands = log.read_text()
    assert "--project-name schemii-test-alpha " in commands
    assert "--profile ai-prototype-runtime rm --stop --force|" in commands
    assert "logs --no-color --tail 200 ingress" in commands
    assert all(word not in commands for word in ("--volumes", "volume rm", "schemii-test-beta", "--project-name schemii-test "))
    assert (state / "last-port").is_file()


@pytest.mark.parametrize("scenario", ["volumes", "no-volumes", "wrong-owner", "remove-fails"])
def test_destroy_checks_ownership_then_removes_only_its_registration(port_launcher, scenario):
    primary, checkout, log, env = port_launcher
    state = record(primary, 8112, "alpha")
    peer = record(primary, 8113, "beta")
    project = "schemii-test-alpha"
    owner = "schemii-test" if scenario == "wrong-owner" else project
    env.update(OWNED_STATE=str(state), DESTROY_SCENARIO=scenario)
    fake = primary.parent / "mock-bin/docker"
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n'
        'case "$1 $2" in\n'
        '  "compose version"|"info "|"ps --filter") exit 0;;\n'
        '  "compose --project-name") for last do :; done; [ "$3" = schemii-test-alpha ] && [ "$last" = down ];;\n'
        '  "volume rm")\n'
        '    [ -d "$OWNED_STATE" ] || exit 96\n'
        '    if flock -n "$OWNED_STATE/.." true || flock -n "$OWNED_STATE/start.lock" true; then exit 96; fi\n'
        '    [ "$DESTROY_SCENARIO" != remove-fails ];;\n'
        '  "volume ls")\n'
        '    if [ "$DESTROY_SCENARIO" != no-volumes ]; then volume=${4#name=^}; printf "%s\\n" "${volume%?}"; fi;;\n'
        f'  "volume inspect") printf "%s/%s\\n" "{owner}" "${{5#*_}}";;\n'
        '  *) exit 97;;\nesac\n'
    )
    result = _run_mocked_launcher(checkout, env, "--stop", "--name", "alpha", "--destroy-data", "--yes")
    commands = log.read_text().splitlines()
    assert (peer / "last-port").is_file()
    if scenario == "wrong-owner":
        assert result.returncode != 0 and "ownership labels do not match" in result.stderr
        assert not any(line.startswith("volume rm") or line.endswith(" down") for line in commands)
        assert state.is_dir()
    elif scenario == "remove-fails":
        assert result.returncode != 0 and "instance state retained" in result.stderr
        assert (state / "last-port").is_file()
        assert "Destroyed instance" not in result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert [line for line in commands if line.startswith("volume rm")] == ([] if scenario == "no-volumes" else [
            f"volume rm {project}_schemii-test-postgres",
            f"volume rm {project}_schemii-test-demo-postgres",
        ])
        assert any(line.endswith(" down") for line in commands)
        assert "Destroyed instance alpha: containers, database volumes and local state removed" in result.stdout
        assert not state.exists()
        listing = _run_mocked_launcher(checkout, env, "--list")
        assert listing.returncode == 0 and "alpha" not in listing.stdout and "beta" in listing.stdout


def test_destroy_refuses_symlinked_registration_and_invalid_name(port_launcher):
    primary, checkout, log, env = port_launcher
    peer = record(primary, 8113, "beta")
    state_root(primary).joinpath("alpha").symlink_to(peer, target_is_directory=True)
    for name in ("alpha", "../secrets"):
        result = _run_mocked_launcher(checkout, env, "--stop", "--name", name, "--destroy-data", "--yes")
        assert result.returncode != 0
        assert (peer / "last-port").is_file()
        assert not log.exists()


def test_destroy_refuses_mismatched_registered_state_path(port_launcher):
    primary, checkout, log, env = port_launcher
    own = record(primary, 8112, "alpha")
    peer = record(primary, 8113, "beta")
    helper = checkout / "dev/instances.sh"
    helper.write_text(helper.read_text().replace(
        "instance_stop() {", 'instance_stop() {\n  isolated_state="$instance_directory/beta"',
    ))
    result = _run_mocked_launcher(checkout, env, "--stop", "--name", "alpha", "--destroy-data", "--yes")
    assert result.returncode != 0 and "unverified isolated project" in result.stderr
    assert (own / "last-port").is_file() and (peer / "last-port").is_file()
    assert "volume rm" not in log.read_text() and " down" not in log.read_text()


def test_resource_guard_warns_and_only_caps_new_registrations(port_launcher):
    primary, checkout, log, env = port_launcher
    record(primary, 8110, "alpha")
    record(primary, 8111, "beta")
    result = _run_mocked_launcher(checkout, env, "--name", "gamma", "--port", "8112")
    assert result.returncode == 0, result.stderr
    assert "3 isolated instances are recorded" in result.stderr and "app 2/2g" in result.stderr
    env["SCHEMII_MAX_INSTANCES"] = "3"
    log.unlink()
    result = _run_mocked_launcher(checkout, env, "--name", "delta", "--port", "8113")
    assert result.returncode != 0 and "would exceed SCHEMII_MAX_INSTANCES=3" in result.stderr
    assert not (state_root(primary) / "delta").exists()
    result = _run_mocked_launcher(checkout, env, "--name", "gamma", "--port", "8113")
    assert result.returncode == 0, result.stderr
    result = _run_mocked_launcher(checkout, env, "--stop", "--name", "gamma", "--destroy-data", "--yes")
    assert result.returncode == 0, result.stderr
    assert not (state_root(primary) / "gamma").exists()
    result = _run_mocked_launcher(checkout, env, "--name", "delta", "--port", "8113")
    assert result.returncode == 0, result.stderr
    assert "3 isolated instances are recorded" in result.stderr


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
    args = ("--name", "alpha", "--port", "8112")
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode == 0, result.stderr
    state = state_root(primary) / "alpha"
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

    result = _run_mocked_launcher(checkout, env, "--name", "alpha", "--port", "9000")
    assert result.returncode == 0, result.stderr
    assert "https://localhost:9000/" in result.stdout
    assert token.read_text() == contents and counter.read_text() == count
    assert (token.stat().st_ino, token.stat().st_mtime_ns) == (initial.st_ino, initial.st_mtime_ns)

    result = _run_mocked_launcher(checkout, env, "--name", "beta", "--port", "8113")
    assert result.returncode == 0, result.stderr
    other = setup_token_file(state_root(primary) / "beta")
    assert other.read_text() != contents
    assert token.read_text() == contents


def test_show_setup_token_is_stdout_only_and_takes_no_locks(port_launcher):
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
    result = _run_mocked_launcher(checkout, env, "--name", "alpha", "--show-setup-token")
    assert result.returncode == 0, result.stderr
    assert result.stdout == value
    assert value.strip() not in result.stderr and "first-admin" in result.stderr
    assert not log.exists()
    assert not (state / "start.lock").exists()


@pytest.mark.parametrize("action", ["--show-setup-token", "--rotate-setup-token"])
@pytest.mark.parametrize(("selector", "error"), [
    ((), "explicit instance"),
    (("--port", "8001"), "takes no --port"),
    (("--port", "8113"), "takes no --port"),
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
    result = _run_mocked_launcher(checkout, env, "--name", "alpha", "--show-setup-token")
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
    args = ("--name", "alpha", "--rotate-setup-token")
    with (state / "start.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = _run_mocked_launcher(checkout, env, *args)
        assert result.returncode != 0 and "lifecycle operation is already running" in result.stderr
        assert file.read_text() == "a" * 64 + "\n"
    inode = file.stat().st_ino
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode == 0, result.stderr
    assert new_token.strip() not in result.stdout + result.stderr
    assert "./start.sh --name alpha" in result.stdout and "inert" in result.stdout
    assert file.read_text() == new_token and file.stat().st_ino != inode
    assert stat.S_IMODE(file.stat().st_mode) == 0o640
    assert file.stat().st_gid == group_reference.stat().st_gid
    assert other.read_text() == "a" * 64 + "\n"
    assert not log.exists()


@pytest.fixture
def admin_launcher(port_launcher):
    import json

    primary, checkout, docker_log, env = port_launcher
    curl_log = primary.parent / "curl.jsonl"
    curl = primary.parent / "mock-bin/curl"
    curl.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "assert argv[0] == '-q' and '--noproxy' in argv and '*' in argv\n"
        "assert ' up --detach ' in Path(os.environ['COMMAND_LOG']).read_text()\n"
        "body = json.load(sys.stdin) if '--data-binary' in argv else None\n"
        "with open(os.environ['CURL_LOG'], 'a') as log:\n"
        "    log.write(json.dumps({'argv': argv, 'body': body}) + '\\n')\n"
        # Exercise the generated certificates against curl's trust inputs offline.
        "if '--insecure' not in argv and '-k' not in argv:\n"
        "    peer = os.getenv('FAKE_PEER_CERT', os.environ['SCHEMII_TEST_TLS_CERTIFICATE'])\n"
        "    verified = subprocess.run([os.environ['REAL_OPENSSL'], 'verify',\n"
        "        '-verify_hostname', 'localhost', '-purpose', 'sslserver',\n"
        "        '-CAfile', argv[argv.index('--cacert') + 1],\n"
        "        '-CApath', argv[argv.index('--capath') + 1], peer], capture_output=True)\n"
        "    if verified.returncode:\n"
        "        print('FAKE-PRIVATE-TLS-DIAGNOSTIC', file=sys.stderr); sys.exit(60)\n"
        "if os.getenv('FAKE_STATUS_FAILURE') and body is None:\n"
        "    print(json.dumps({'enabled': True, 'setup_required': True}))\n"
        "    print('FAKE-SENSITIVE-RESPONSE', file=sys.stderr); sys.exit(22)\n"
        "if body is None:\n"
        "    print(json.dumps({'enabled': True, 'setup_required': not os.getenv('FAKE_ACCOUNTS') "
        "and not Path(os.environ['CURL_CREATED']).exists()}))\n"
        "elif os.getenv('FAKE_SETUP_FAILURE'):\n"
        "    print(body, file=sys.stderr); print(body); sys.exit(22)\n"
        "else:\n"
        "    Path(os.environ['CURL_CREATED']).touch()\n"
        "    print(200)\n"
    )
    curl.chmod(0o755)
    openssl = primary.parent / "mock-bin/openssl"
    openssl.write_text(
        '#!/bin/sh\nif [ "$*" = "rand -hex 32" ]; then printf "%064d\\n" 1; '
        'else exec "$REAL_OPENSSL" "$@"; fi\n'
    )
    openssl.chmod(0o755)
    env.update(CURL_LOG=str(curl_log), CURL_CREATED=str(primary.parent / "created"), REAL_OPENSSL=shutil.which("openssl"))
    return primary, checkout, env, curl_log, json


def admin_credentials_file(primary):
    return state_root(primary) / "review/secrets/instance_admin_credentials"


def test_admin_created_once_and_credentials_follow_name_on_port_move(admin_launcher):
    primary, checkout, env, log, json = admin_launcher
    args = ("--name", "review")
    result = _run_mocked_launcher(checkout, env, *args, "--port", "8123", trace=True)
    assert result.returncode == 0, result.stderr
    assert "First administrator created" in result.stdout
    file = admin_credentials_file(primary)
    contents = file.read_text()
    password = contents.splitlines()[1].removeprefix("password=")
    assert contents == f"username=admin\npassword={password}\n"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert str(file) in result.stdout and "--show-admin-credentials" in result.stdout
    status, setup = map(json.loads, log.read_text().splitlines())
    origin = "https://localhost:8123"
    assert status["argv"][-1] == f"{origin}/api/v1/auth/status" and status["body"] is None
    assert setup["argv"][-1] == f"{origin}/api/v1/auth/setup"
    assert f"Origin: {origin}" in setup["argv"]
    assert "Content-Type: application/json" in setup["argv"]
    tls = state_root(primary) / "review/tls"
    for request in (status, setup):
        argv = request["argv"]
        assert argv[0] == "-q" and argv[argv.index("--noproxy") + 1] == "*"
        assert argv[argv.index("--resolve") + 1] == "localhost:8123:127.0.0.1"
        assert argv[argv.index("--proto") + 1] == "=https"
        assert argv[argv.index("--cacert") + 1] == str(tls / "localhost.crt")
        assert argv[argv.index("--capath") + 1] == str(tls)
        assert not {"--insecure", "-k", "--location", "-L"}.intersection(argv)
    assert setup["argv"][setup["argv"].index("--data-binary") + 1] == "@-"
    assert setup["body"] == {
        "username": "admin", "display_name": "Administrator",
        "password": password, "setup_token": setup_token_file(file.parent.parent).read_text().strip(),
    }
    for value in (password, setup["body"]["setup_token"]):
        assert value not in result.stdout + result.stderr + " ".join(setup["argv"])

    inode = file.stat().st_ino
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode == 0 and "setup already completed" in result.stdout
    assert _run_mocked_launcher(checkout, env, *args, "--stop").returncode == 0
    result = _run_mocked_launcher(checkout, env, *args, "--port", "9000")
    assert result.returncode == 0 and "setup already completed" in result.stdout
    assert log.read_text().count("/api/v1/auth/setup") == 1
    assert file.read_text() == contents and file.stat().st_ino == inode
    result = _run_mocked_launcher(checkout, env, *args, "--no-auto-admin")
    assert result.returncode == 0 and "--show-admin-credentials" not in result.stdout


def test_admin_rejects_peer_certificate_on_reused_port_before_setup(admin_launcher):
    primary, checkout, env, log, json = admin_launcher
    result = _run_mocked_launcher(
        checkout, env, "--name", "peer", "--port", "8123", "--no-auto-admin"
    )
    assert result.returncode == 0, result.stderr
    assert _run_mocked_launcher(checkout, env, "--name", "peer", "--stop").returncode == 0
    peer_cert = state_root(primary) / "peer/tls/localhost.crt"
    env.update(FAKE_PEER_CERT=str(peer_cert), SCHEMII_TEST_TLS_CERTIFICATE=str(peer_cert))
    result = _run_mocked_launcher(checkout, env, "--name", "review", "--port", "8123", trace=True)
    assert result.returncode == 0 and "Schemii is ready" in result.stdout
    assert "Could not read first-admin setup status" in result.stderr
    assert "FAKE-PRIVATE-TLS-DIAGNOSTIC" not in result.stderr + result.stdout
    assert not admin_credentials_file(primary).exists()
    (status,) = map(json.loads, log.read_text().splitlines())
    argv = status["argv"]
    assert argv[-1].endswith("/api/v1/auth/status") and status["body"] is None
    assert argv[argv.index("--cacert") + 1] == str(state_root(primary) / "review/tls/localhost.crt")


@pytest.mark.parametrize("failure", ["FAKE_SETUP_FAILURE", "FAKE_STATUS_FAILURE"])
def test_admin_api_failure_leaves_instance_ready_without_response_output(admin_launcher, failure):
    primary, checkout, env, log, json = admin_launcher
    result = _run_mocked_launcher(checkout, {**env, failure: "1"}, "--name", "review", "--port", "8123", trace=True)
    assert result.returncode == 0 and "Schemii is ready" in result.stdout
    assert "Warning:" in result.stderr and "FAKE-SENSITIVE-RESPONSE" not in result.stderr + result.stdout
    file = admin_credentials_file(primary)
    if failure == "FAKE_SETUP_FAILURE":
        saved = file.read_text()
        password = json.loads(log.read_text().splitlines()[-1])["body"]["password"]
        assert password not in result.stderr + result.stdout
        result = _run_mocked_launcher(checkout, env, "--name", "review")
        assert result.returncode == 0 and "First administrator created" in result.stdout
        assert file.read_text() == saved
    else:
        assert not file.exists()
        assert "/api/v1/auth/setup" not in log.read_text()


@pytest.mark.parametrize(("overrides", "flags", "expects_status"), [
    ({"FAKE_ACCOUNTS": "1"}, (), True),
    ({"SCHEMII_AUTO_ADMIN": "0"}, (), False),
    ({}, ("--no-auto-admin",), False),
])
def test_admin_existing_accounts_or_opt_out_do_not_generate_file(admin_launcher, overrides, flags, expects_status):
    primary, checkout, env, log, _ = admin_launcher
    result = _run_mocked_launcher(checkout, {**env, **overrides}, "--name", "review", "--port", "8123", *flags)
    assert result.returncode == 0, result.stderr
    assert not admin_credentials_file(primary).exists()
    assert "instance_admin_credentials" not in result.stdout and "--show-admin-credentials" not in result.stdout
    assert log.exists() == expects_status
    if expects_status:
        assert "no saved administrator credentials" in result.stdout
        assert "/api/v1/auth/setup" not in log.read_text()
    else:
        assert "automatic administrator setup" in result.stdout.lower()


def test_show_admin_credentials_is_private_stdout_only_without_docker_or_lock(admin_launcher):
    primary, checkout, env, curl_log, _ = admin_launcher
    instance = record(primary, 8123, "review")
    file = admin_credentials_file(primary)
    file.parent.mkdir()
    contents = "username=admin\npassword=" + "b" * 64 + "\n"
    file.write_text(contents)
    file.chmod(0o600)
    result = _run_mocked_launcher(checkout, env, "--name", "review", "--show-admin-credentials")
    assert result.returncode == 0 and result.stdout == contents
    assert "Keep these credentials private" in result.stderr and "b" * 64 not in result.stderr
    assert not (instance / "start.lock").exists()
    assert not Path(env["COMMAND_LOG"]).exists() and not curl_log.exists()
    file.chmod(0o640)
    result = _run_mocked_launcher(checkout, env, "--name", "review", "--show-admin-credentials")
    assert result.returncode != 0 and not result.stdout
    result = _run_mocked_launcher(checkout, {**env, "FAKE_ACCOUNTS": "1"}, "--name", "review")
    assert result.returncode == 0 and "--show-admin-credentials" not in result.stdout


@pytest.mark.parametrize("args", [
    ("--show-admin-credentials",),
    ("--port", "8001", "--show-admin-credentials"),
    ("--name", "missing", "--show-admin-credentials"),
    ("--name", "review", "--show-admin-credentials"),
    ("--no-auto-admin",),
    ("--port", "8001", "--no-auto-admin"),
    ("--name", "review", "--stop", "--no-auto-admin"),
])
def test_admin_actions_refuse_canonical_or_missing_credentials(admin_launcher, args):
    primary, checkout, env, log, _ = admin_launcher
    record(primary, 8123, "review")
    result = _run_mocked_launcher(checkout, env, *args)
    assert result.returncode != 0 and not result.stdout
    assert not log.exists() and not Path(env["COMMAND_LOG"]).exists()


def test_canonical_start_never_probes_admin_status(admin_launcher):
    _, checkout, env, log, _ = admin_launcher
    result = _run_mocked_launcher(checkout, env)
    assert result.returncode == 0, result.stderr
    assert "show-admin-credentials" not in result.stdout
    assert not log.exists()
