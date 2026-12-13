"""Selected checks must retain ownership closure and fail closed on unknown changes."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.ci.classify_changes import classify, load_classification
from scripts.ci.test_selection import (
    NATIVE_MARKDOWN,
    NATIVE_SKILL,
    CACHE_PROFILE,
    CACHE_SOURCE,
    CACHE_TEST,
    INSPECTION_PROFILE,
    INSPECTION_SOURCES,
    INSPECTION_TEST,
    INSPECTION_PYTHON,
    valid_scope,
    coverage_policy,
    expected_scope,
    browser_shards,
    PATHS,
    PROFILES,
    PYTHON_PATHS,
    commands,
    layers,
    select_paths,
)

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "local_selection", ROOT / "scripts/test-changes.py"
)
local_selection = importlib.util.module_from_spec(spec)
spec.loader.exec_module(local_selection)


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def commit(root):
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "owned fixture")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def repository(tmp_path):
    git(tmp_path, "init", "--quiet", "--initial-branch=main")
    git(tmp_path, "config", "user.name", "Owned fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    for profile, paths in PATHS.items():
        path = tmp_path / sorted(paths)[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original\n")
    return tmp_path, commit(tmp_path)


@pytest.mark.parametrize("profile", sorted(PATHS))
def test_existing_owned_modification_selects_only_for_pr(repository, profile):
    root, base = repository
    path = sorted(PATHS[profile])[0]
    (root / path).write_text("changed\n")
    head = commit(root)
    result = classify(root, "pull_request", base, head)
    assert (
        result["profile"] == profile and result["reason"] == "verified-owned-pr-change"
    )
    assert classify(root, "push", base, head)["profile"] == "full"
    assert classify(root, "workflow_dispatch", base, head)["profile"] == "full"
    assert select_paths([("M", [path]) for path in PATHS[profile]]) == profile


def test_frozen_paths_are_existing_disjoint_leaves_with_no_policy_or_shared_helpers():
    all_paths = [path for paths in PATHS.values() for path in paths]
    assert len(all_paths) == len(set(all_paths))
    assert all((ROOT / path).is_file() for path in all_paths)
    for path in (
        "tests/conftest.py",
        "tests/inspection_fixtures.py",
        "tests/test_ci_timing.py",
        "tests/test_test_selection.py",
        "testing/launcher.sh",
        "testing/compose.yaml",
        "tests/e2e/global-setup.js",
        "src/schemii/schemoo/web/model.js",
        "package.json",
    ):
        assert select_paths([("M", [path])]) == "full"
    assert PYTHON_PATHS["harness"] == PYTHON_PATHS["load"]
    assert "tests/test_load_planner.py" in PYTHON_PATHS["harness"]
    assert "python" not in layers("frontend-tests")
    assert "python" not in layers("e2e-tests")


@pytest.mark.parametrize(
    "change", ["new", "delete", "rename", "mode", "symlink", "mixed", "unknown"]
)
def test_unsafe_status_or_mixed_owners_uses_full(repository, change):
    root, base = repository
    path = root / sorted(PATHS["native"])[0]
    if change == "delete":
        path.unlink()
    elif change == "rename":
        path.rename(path.with_name("new-owner.py"))
    elif change == "mode":
        path.chmod(0o755)
    elif change == "symlink":
        path.unlink()
        path.symlink_to("unknown")
    else:
        path.write_text("modified\n")
        other = root / (
            sorted(PATHS["frontend-tests"])[0]
            if change == "mixed"
            else "testing/agents/new-owner.py"
        )
        if change in {"new", "unknown", "mixed"}:
            other.parent.mkdir(parents=True, exist_ok=True)
            other.write_text("unknown\n")
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


@pytest.mark.parametrize("status", ["dirty", "staged", "untracked"])
def test_local_plan_includes_actual_uncommitted_state_and_unknown_work_uses_full(
    repository, status
):
    root, base = repository
    path = root / sorted(PATHS["frontend-tests"])[0]
    path.write_text("changed\n")
    commit(root)
    assert (
        local_selection.plan(root, base)["classification"]["profile"]
        == "frontend-tests"
    )
    if status == "untracked":
        path = root / "untracked-test.py"
    path.write_text("local content\n")
    if status == "staged":
        git(root, "add", str(path))
    selected = local_selection.plan(root, base)
    assert selected["classification"]["profile"] == (
        "full" if status == "untracked" else "frontend-tests"
    )
    assert str(path.relative_to(root)) in selected["changed_paths"]
    assert selected["local_status"] and path.name in " ".join(selected["local_status"])


@pytest.mark.parametrize("profile", sorted(PATHS))
@pytest.mark.parametrize("status", ["unstaged", "staged", "both"])
def test_local_owned_modifications_retain_complete_closure(repository, profile, status):
    root, base = repository
    path = sorted(PATHS[profile])[0]
    (root / path).write_text("staged content\n")
    if status != "unstaged":
        git(root, "add", path)
    if status == "both":
        (root / path).write_text("unstaged content\n")
    selected = local_selection.plan(root, base)
    assert selected["classification"]["valid"]
    assert selected["classification"]["profile"] == profile
    assert selected["classification"]["scope"] == "local-worktree"
    assert selected["changed_paths"] == [path]
    expected = commands(profile, base)
    if path in NATIVE_MARKDOWN:
        expected.insert(
            0,
            [
                "python3",
                "scripts/ci/validate_reports.py",
                "--native-documents",
                path,
                "--output",
                ".schemii/test-selection/native-documents.json",
            ],
        )
    assert selected["commands"] == expected
    assert selected["feedback"]["acceptance"] is False
    assert selected["feedback"]["pending_layers"] == sorted(
        layers(profile) & {"postgres", "browser"}
    )
    manifest = root / "local-classification.json"
    manifest.write_text(json.dumps(selected["classification"]))
    with pytest.raises(ValueError, match="classification"):
        load_classification(manifest)


def test_local_staged_reversal_retains_complete_ownership_union(repository):
    root, base = repository
    frontend = sorted(PATHS["frontend-tests"])[0]
    native = sorted(PATHS["native"])[0]
    (root / frontend).write_text("committed frontend\n")
    commit(root)
    (root / native).write_text("staged native\n")
    git(root, "add", native)
    (root / native).write_text("original\n")
    # The net base-to-worktree diff hides native; the index remains part of the plan.
    assert git(root, "diff", "--name-only", base) == frontend
    selected = local_selection.plan(root, base)
    assert selected["classification"]["profile"] == "full"
    assert selected["changed_paths"] == sorted([frontend, native])


def test_local_same_owner_staged_reversal_remains_owned(repository):
    root, base = repository
    path = sorted(PATHS["frontend-tests"])[0]
    (root / path).write_text("changed\n")
    git(root, "add", path)
    (root / path).write_text("original\n")
    assert not git(root, "diff", "--name-only", base)
    selected = local_selection.plan(root, base)
    assert selected["classification"]["profile"] == "frontend-tests"
    assert selected["changed_paths"] == [path]


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_local_hidden_shared_index_edits_cannot_select_narrow_feedback(
    repository, flag
):
    root, _ = repository
    shared = "tests/conftest.py"
    (root / shared).write_text("original shared\n")
    base = commit(root)
    git(root, "update-index", flag, shared)
    (root / shared).write_text("hidden shared modification\n")
    name = sorted(PATHS["frontend-tests"])[0]
    (root / name).write_text("frontend modification\n")
    assert git(root, "diff", "--name-only", base) == name
    selected = local_selection.plan(root, base)
    assert selected["classification"]["profile"] == "full"
    assert selected["classification"]["reason"] == "unsupported-local-index"
    assert selected["changed_paths"] == [name]
    assert selected["unverified_paths"] == [shared]


@pytest.mark.parametrize("work", ["dirty", "committed", "reports"])
def test_local_hidden_shared_executable_mode_uses_full(repository, work):
    root, _ = repository
    launcher = root / "start.sh"
    launcher.write_text("owned launcher fixture\n")
    launcher.chmod(0o755)
    base = commit(root)
    name = (
        "docs/audits/2026-10-02-owned-report.md"
        if work == "reports"
        else sorted(PATHS["frontend-tests"])[0]
    )
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text("# Changed owned fixture\n")
    if work != "dirty":
        commit(root)
    git(root, "config", "core.fileMode", "false")
    launcher.chmod(0o644)
    assert git(root, "diff", "--name-only", base) == name
    selected = local_selection.plan(root, base)
    assert selected["classification"]["valid"]
    assert selected["classification"]["profile"] == "full"
    assert selected["classification"]["reason"] == "unreliable-local-file-discovery"
    assert selected["changed_paths"] == [name]


def test_local_hidden_shared_symlink_type_uses_full(repository):
    root, _ = repository
    shared = root / "shared-link"
    shared.symlink_to("unowned-target")
    base = commit(root)
    git(root, "config", "core.symlinks", "false")
    shared.unlink()
    shared.write_text("unowned-target")
    name = sorted(PATHS["frontend-tests"])[0]
    (root / name).write_text("frontend modification\n")
    # Git can treat a regular file as the unchanged symlink's checkout representation.
    assert git(root, "diff", "--name-only", base) == name
    selected = local_selection.plan(root, base)
    assert selected["classification"]["valid"]
    assert selected["classification"]["profile"] == "full"
    assert selected["classification"]["reason"] == "unreliable-local-file-discovery"


@pytest.mark.parametrize(
    "change",
    [
        "new",
        "delete",
        "rename",
        "mode",
        "staged-mode-reversal",
        "ignored-mode",
        "symlink",
        "staged-symlink-reversal",
        "mixed",
        "shared",
        "conflict",
    ],
)
def test_local_unsafe_git_states_use_full_and_preserve_names(repository, change):
    root, base = repository
    name = sorted(PATHS["native"])[0]
    path = root / name
    expected = {name}
    if change == "new":
        path = root / sorted(PATHS["native"])[1]
        expected = {path.relative_to(root).as_posix()}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("new frozen sibling\n")
        git(root, "add", str(path))
    elif change == "delete":
        path.unlink()
    elif change == "rename":
        target = path.with_name("renamed-owner")
        git(root, "mv", str(path), str(target))
        expected.add(target.relative_to(root).as_posix())
    elif change in {"mode", "staged-mode-reversal", "ignored-mode"}:
        if change == "ignored-mode":
            git(root, "config", "core.fileMode", "false")
            path.write_text("content ensures the physical mode is checked\n")
        path.chmod(0o755)
        if change == "staged-mode-reversal":
            git(root, "add", name)
            path.chmod(0o644)
    elif change in {"symlink", "staged-symlink-reversal"}:
        path.unlink()
        path.symlink_to("unowned-target")
        if change == "staged-symlink-reversal":
            git(root, "add", name)
            path.unlink()
            path.write_text("original\n")
    elif change in {"mixed", "shared"}:
        other = (
            sorted(PATHS["frontend-tests"])[0]
            if change == "mixed"
            else "tests/conftest.py"
        )
        if change == "shared":
            (root / other).write_text("original shared\n")
            base = commit(root)
        path.write_text("native modification\n")
        (root / other).write_text("other owner\n")
        expected.add(other)
    else:
        blob = git(root, "rev-parse", f"HEAD:{name}")
        subprocess.run(
            ["git", "update-index", "--index-info"],
            cwd=root,
            check=True,
            text=True,
            input=f"0 {'0' * 40}\t{name}\n"
            + "".join(f"100644 {blob} {stage}\t{name}\n" for stage in (1, 2, 3)),
        )
    selected = local_selection.plan(root, base)
    assert selected["classification"]["valid"]
    assert selected["classification"]["profile"] == "full"
    assert set(selected["changed_paths"]) == expected


def test_local_existing_executable_with_stable_mode_remains_owned(repository):
    root, base = repository
    name = sorted(PATHS["harness"])[0]
    path = root / name
    path.chmod(0o755)
    base = commit(root)
    path.write_text("modified executable\n")
    assert local_selection.plan(root, base)["classification"]["profile"] == "harness"


def test_local_bad_comparison_cannot_run_feedback(repository):
    root, _ = repository
    selected = local_selection.plan(root, "nonexistent-base")
    assert not selected["classification"]["valid"]
    assert selected["classification"]["profile"] == "full"
    assert local_selection.execute(root, selected, feedback=True) == 2


def test_local_feedback_cli_runs_owned_node_and_keeps_browser_pending(repository):
    root, base = repository
    name = sorted(PATHS["e2e-tests"])[0]
    (root / name).write_text("changed browser check\n")
    # An actual executable proves the CLI runs npm test and never reaches npm ci.
    bin_directory = root.with_name(root.name + "-bin")
    bin_directory.mkdir()
    npm = bin_directory / "npm"
    npm.write_text(
        f"#!{sys.executable}\nimport json,os,pathlib,sys\n"
        "assert sys.argv[1:] == ['test']\n"
        "assert 'SCHEMII_TEST_SOURCE_DSN' not in os.environ\n"
        "assert 'SCHEMII_DEVOPS280_POSTGRES' not in os.environ\n"
        "pathlib.Path('executed.json').write_text(json.dumps(sys.argv[1:]))\n"
    )
    npm.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": str(bin_directory) + os.pathsep + os.environ["PATH"],
        "SCHEMII_TEST_SOURCE_DSN": "private-source-sentinel",
        "SCHEMII_DEVOPS280_POSTGRES": "1",
    }
    for key in (
        "SCHEMII_E2E_BOOTSTRAP",
        "SCHEMII_E2E_CREDENTIALS_FILE",
        "SCHEMII_E2E_USERNAME",
        "SCHEMII_E2E_PASSWORD",
    ):
        environment.pop(key, None)
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/test-changes.py"),
            "--base",
            base,
            "--feedback",
        ],
        cwd=root,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "private-source-sentinel" not in result.stdout + result.stderr
    assert json.loads((root / "executed.json").read_text()) == ["test"]
    assert "full acceptance is not established" in result.stdout
    assert "Required pending acceptance layers: browser" in result.stdout


def test_local_clean_report_execution_records_classification(repository):
    root, base = repository
    report = root / "docs/audits/2026-10-02-owned-report.md"
    report.parent.mkdir(parents=True)
    report.write_text("# Owned report\n")
    commit(root)
    selected = local_selection.plan(root, base)
    assert selected["classification"]["profile"] == "reports"
    selected["commands"] = [
        [
            sys.executable,
            "-c",
            "import json,pathlib; assert json.loads(pathlib.Path('.schemii/test-selection/classification.json').read_text())['schema'] == 2",
        ]
    ]
    assert local_selection.execute(root, selected) == 0
    assert (
        load_classification(root / ".schemii/test-selection/classification.json")[
            "profile"
        ]
        == "reports"
    )
    report.write_text("# Dirty report\n")
    assert local_selection.plan(root, base)["classification"]["profile"] == "full"


@pytest.mark.parametrize(
    "mutation",
    [
        {"schema": 1},
        {"base": 42},
        {"profile": "invented"},
        {"profile": "reports"},
        {"reason": "full-validation"},
        {"valid": False},
    ],
)
def test_selection_manifest_rejects_stale_unknown_or_unproven_profile(
    tmp_path, mutation
):
    value = {
        "schema": 2,
        "lane": "source",
        "profile": "native",
        "valid": True,
        "reason": "verified-owned-pr-change",
        "base": "a" * 40,
        "head": "b" * 40,
        "comparison_base": "a" * 40,
        "markdown": [],
        **mutation,
    }
    path = tmp_path / "classification.json"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="classification"):
        load_classification(path)


def test_local_execution_runs_required_sentinels_and_stops_on_actual_failure(tmp_path):
    # Execute actual argv rather than claiming selection from YAML string mentions.
    runner = tmp_path / "scripts/ci/python-tests.py"
    runner.parent.mkdir(parents=True)
    runner.write_text(
        "import pathlib,sys,subprocess\npathlib.Path('invocation.json').write_text(__import__('json').dumps(sys.argv[1:]))\nraise SystemExit(subprocess.call([sys.executable,'-m','pytest','-q',*sys.argv[1:]]))\n"
    )
    for family in ("testing/agents", "testing/harness", "tests"):
        directory = tmp_path / family
        directory.mkdir(parents=True, exist_ok=True)
        (
            directory
            / (
                "test_load_planner.py"
                if family == "tests"
                else "test_" + directory.name + ".py"
            )
        ).write_text("def test_owned():\n    assert True\n")
    excluded = tmp_path / "tests/test_product.py"
    excluded.write_text(
        "def test_excluded():\n    raise AssertionError('excluded product sentinel')\n"
    )
    argv = next(
        argv
        for argv in commands("harness", "HEAD")
        if "scripts/ci/python-tests.py" in argv
    )
    argv[0] = sys.executable
    selected = {
        "classification": {"valid": True, "profile": "harness"},
        "layers": ["python"],
        "commands": [argv],
    }
    assert local_selection.execute(tmp_path, selected) == 0
    assert json.loads((tmp_path / "invocation.json").read_text()) == list(
        PYTHON_PATHS["harness"]
    )
    (tmp_path / "testing/harness/test_harness.py").write_text(
        "def test_owned():\n    assert False, 'planted selected failure'\n"
    )
    assert local_selection.execute(tmp_path, selected) == 1


def test_full_local_plan_preserves_launcher_postgres_and_backup_verification():
    argv = commands("full", "origin/main")
    assert ["python", "scripts/ci/python-tests.py"] in argv
    assert ["./start.sh"] in argv
    assert [
        command[1]
        for command in argv
        if command[0] == "./start.sh" and len(command) > 1
    ] == ["--backup", "--verify-backup"]
    assert any("tests/integration" in value for value in argv)
    assert all("docker" not in value and "sudo" not in value for value in argv)


@pytest.mark.parametrize("profile", ["full", "e2e-tests"])
def test_real_layer_prerequisites_allow_earlier_feedback_but_block_acceptance(
    tmp_path, monkeypatch, capsys, profile
):
    for name in (
        "SCHEMII_TEST_METADATA_DSN",
        "SCHEMII_E2E_BOOTSTRAP",
        "SCHEMII_E2E_CREDENTIALS_FILE",
        "SCHEMII_E2E_USERNAME",
        "SCHEMII_E2E_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)
    sentinel = [
        sys.executable,
        "-c",
        "from pathlib import Path; Path('cheap-check').write_text('passed')",
    ]
    real = (
        [
            local_selection.POSTGRES_COMMAND,
            local_selection.BROWSER_BOUNDARY,
            ["./start.sh"],
        ]
        if profile == "full"
        else [local_selection.BROWSER_BOUNDARY, ["./start.sh"]]
    )
    selected = {
        "classification": {"valid": True, "profile": profile},
        "layers": sorted(layers(profile)),
        "commands": [sentinel, *real],
    }
    assert local_selection.execute(tmp_path, selected) == 2
    assert (tmp_path / "cheap-check").read_text() == "passed"
    assert "acceptance pending" in capsys.readouterr().err
    assert local_selection.execute(tmp_path, selected, feedback=True) == 0
    output = capsys.readouterr().out
    assert "full acceptance is not established" in output
    prefix = "Required pending acceptance layers:"
    expected = "browser, postgres" if profile == "full" else "browser"
    assert [line for line in output.splitlines() if line.startswith(prefix)] == [
        f"{prefix} {expected}"
    ]


def test_local_failed_cheap_check_stops_before_real_prerequisites(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("SCHEMII_TEST_METADATA_DSN", raising=False)
    selected = {
        "classification": {"valid": True, "profile": "full"},
        "layers": sorted(layers("full")),
        "commands": [
            [sys.executable, "-c", "raise SystemExit(7)"],
            local_selection.POSTGRES_COMMAND,
        ],
    }
    assert local_selection.execute(tmp_path, selected) == 7
    assert local_selection.execute(tmp_path, selected, feedback=True) == 7


def test_local_configured_pg_runs_before_missing_browser_boundary(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("SCHEMII_TEST_METADATA_DSN", "owned-test-dsn")
    monkeypatch.setenv("SCHEMII_TEST_METADATA_PASSWORD", "owned-test-password")
    monkeypatch.setenv("SCHEMII_TEST_SOURCE_DSN", "owned-source-dsn")
    monkeypatch.setenv("SCHEMII_TEST_SOURCE_PASSWORD", "owned-source-password")
    for name in (
        "SCHEMII_E2E_BOOTSTRAP",
        "SCHEMII_E2E_CREDENTIALS_FILE",
        "SCHEMII_E2E_USERNAME",
        "SCHEMII_E2E_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)
    observed = []

    def run(argv, **kwargs):
        observed.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(local_selection.subprocess, "run", run)
    selected = {
        "classification": {"valid": True, "profile": "full"},
        "layers": sorted(layers("full")),
        "commands": [
            ["npm", "test"],
            local_selection.POSTGRES_COMMAND,
            local_selection.BROWSER_BOUNDARY,
            ["./start.sh"],
        ],
    }
    assert local_selection.execute(tmp_path, selected) == 2
    assert observed == [
        ["npm", "test"],
        [sys.executable, *local_selection.POSTGRES_COMMAND[1:]],
    ]
    assert selected["commands"][1] == local_selection.POSTGRES_COMMAND
    assert "Browser acceptance pending" in capsys.readouterr().err


@pytest.mark.parametrize("profile", sorted(PROFILES - {"reports"}))
def test_local_feedback_retains_every_selected_deterministic_command(profile):
    selected = commands(profile, "origin/main")
    feedback = local_selection.feedback_commands(selected)
    assert ["npm", "test"] in feedback
    if "python" in layers(profile):
        assert [
            "python",
            "scripts/ci/python-tests.py",
            *PYTHON_PATHS.get(profile, ()),
        ] in feedback
    assert all(argv not in feedback for argv in selected if argv[0] == "./start.sh")
    assert local_selection.POSTGRES_COMMAND not in feedback
    assert local_selection.BROWSER_BOUNDARY not in feedback


@pytest.mark.parametrize(
    "paths, expected",
    [
        ([CACHE_SOURCE], CACHE_PROFILE),
        ([CACHE_SOURCE, CACHE_TEST], CACHE_PROFILE),
        ([CACHE_TEST], "frontend-tests"),
        ([CACHE_TEST, "tests/frontend/csv.test.js"], "frontend-tests"),
        ([CACHE_SOURCE, CACHE_TEST, "tests/frontend/csv.test.js"], "full"),
        ([CACHE_SOURCE, "src/schemii/schemer/web/studio.js"], "full"),
        ([CACHE_SOURCE, "tests/e2e/schemer-dashboards.spec.js"], "full"),
        ([CACHE_SOURCE, "tests/test_frontend.py"], "full"),
        ([CACHE_SOURCE, "scripts/ci/coverage-profiles.json"], "full"),
    ],
)
def test_cache_source_present_exact_pair_precedence(repository, paths, expected):
    root, _ = repository
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("baseline\n")
    base = commit(root)
    for path in paths:
        (root / path).write_text("changed\n")
    # Dirty and staged selection proves the complete union before hosted proof.
    assert local_selection.plan(root, base)["classification"]["profile"] == expected
    git(root, "add", ".")
    assert local_selection.plan(root, base)["classification"]["profile"] == expected
    head = commit(root)
    assert classify(root, "pull_request", base, head)["profile"] == expected
    assert classify(root, "push", base, head)["profile"] == "full"
    assert classify(root, "workflow_dispatch", base, head)["profile"] == "full"


@pytest.mark.parametrize(
    "damage",
    [
        "new",
        "delete",
        "rename",
        "mode",
        "symlink",
        "index",
        "mixed-staged",
        "hidden-mode",
    ],
)
def test_cache_profile_unsafe_git_boundaries_stay_full(repository, damage):
    root, base = repository
    source = root / CACHE_SOURCE
    if damage == "new":
        source.unlink()
        base = commit(root)
        source.write_text("new\n")
    elif damage == "delete":
        source.unlink()
    elif damage == "rename":
        source.rename(source.with_name("cache-renamed.js"))
    elif damage == "mode":
        source.chmod(0o755)
    elif damage == "symlink":
        source.unlink()
        source.symlink_to("unowned.js")
    elif damage == "index":
        git(root, "update-index", "--assume-unchanged", CACHE_SOURCE)
        source.write_text("hidden\n")
    elif damage == "mixed-staged":
        source.write_text("changed\n")
        shared = root / "package.json"
        shared.write_text("original\n")
        base = commit(root)
        shared.write_text("staged change\n")
        git(root, "add", "package.json")
        shared.write_text("original\n")
        source.write_text("changed again\n")
    else:
        git(root, "config", "core.fileMode", "false")
        source.write_text("changed\n")
    assert local_selection.plan(root, base)["classification"]["profile"] == "full"
    if damage not in {"index", "hidden-mode", "mixed-staged"}:
        assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


def test_cache_local_plan_covers_owned_files_without_database_backup():
    policy = coverage_policy()
    expected = {
        "schemer-dashboards",
        "shared-report-live",
        "schemoo-column-comparisons",
        "schemoo-repetition-live",
        "schemer-ai-live",
        "account-brand-navigation",
        "accounts",
        "quick-start",
    }
    assert set(policy["files"]) == {f"tests/e2e/{file}.spec.js" for file in expected}
    selected = commands(CACHE_PROFILE, "origin/main")
    assert selected[0] == ["npm", "test"]
    assert [
        "python",
        "scripts/ci/python-tests.py",
        "tests/test_frontend.py",
    ] in selected
    assert not any("--backup" in argv for argv in selected)


@pytest.mark.parametrize(
    "damage",
    [
        "boolean-schema",
        "schema",
        "profile",
        "missing-file",
        "duplicate-shard",
        "case",
        "skip",
    ],
)
def test_cache_policy_rejects_malformed_frozen_inventory(monkeypatch, damage):
    policy = coverage_policy()
    if damage == "boolean-schema":
        policy["schema"] = True
    elif damage == "schema":
        policy["schema"] = 2
    elif damage == "profile":
        policy["profile"] = "full"
    elif damage == "missing-file":
        policy["files"].pop()
    elif damage == "duplicate-shard":
        policy["browser"]["desktop-chromium"]["shards"][1] = policy["browser"][
            "desktop-chromium"
        ]["shards"][0]
    elif damage == "case":
        next(iter(policy["python"]["files"].values())).append("not-a-case-hash")
    else:
        policy["python"]["allowed_skips"] = [
            next(iter(policy["python"]["files"].values()))[0]
        ]
    monkeypatch.setattr("scripts.ci.test_selection.json.loads", lambda _: policy)
    with pytest.raises(ValueError):
        coverage_policy()


@pytest.mark.parametrize("command", ["python", "python3"])
def test_local_children_keep_planner_interpreter_without_path_activation(
    tmp_path, monkeypatch, capsys, command
):
    monkeypatch.setenv("PATH", "/not-an-activated-python-environment")
    argv = [
        command,
        "-c",
        "import json,pathlib,sys; pathlib.Path('interpreter.json').write_text(json.dumps({'executable':sys.executable,'prefix':sys.prefix}))",
    ]
    selected = {
        "classification": {"valid": True, "profile": CACHE_PROFILE},
        "layers": ["python"],
        "commands": [argv],
    }
    assert local_selection.execute(tmp_path, selected, feedback=True) == 0
    actual = json.loads((tmp_path / "interpreter.json").read_text())
    assert actual == {"executable": sys.executable, "prefix": sys.prefix}
    assert selected["commands"] == [argv]
    assert f"+ {sys.executable} " in capsys.readouterr().out


@pytest.mark.parametrize(
    "profile,total",
    [
        ("full", 6),
        ("e2e-tests", 6),
        (CACHE_PROFILE, 3),
        (INSPECTION_PROFILE, 1),
        ("frontend-tests", 0),
    ],
)
def test_local_browser_commands_cover_each_selected_project_and_shard_once(
    profile, total
):
    browser = [
        tuple(argv[-3:])
        for argv in commands(profile, "origin/main")
        if "scripts/ci/run-browser-shard.mjs" in argv
    ]
    assert sorted(browser) == sorted(
        (f"--project={project}", f"--shard={shard}/{total}", f"--profile={profile}")
        for project in ("desktop-chromium", "android-chromium")
        for shard in range(1, total + 1)
    )


@pytest.mark.parametrize(
    "paths",
    [
        [sorted(INSPECTION_SOURCES)[0]],
        [sorted(INSPECTION_SOURCES)[-1]],
        sorted(INSPECTION_SOURCES),
        [*sorted(INSPECTION_SOURCES), INSPECTION_TEST],
    ],
)
def test_inspection_exact_source_present_ownership_selects_pr_and_local(
    repository, paths
):
    root, _ = repository
    for path in [*INSPECTION_SOURCES, INSPECTION_TEST]:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("original inspected owner\n")
    base = commit(root)
    for path in paths:
        (root / path).write_text("reviewed source change\n")
    assert (
        local_selection.plan(root, base)["classification"]["profile"]
        == INSPECTION_PROFILE
    )
    head = commit(root)
    assert classify(root, "pull_request", base, head)["profile"] == INSPECTION_PROFILE
    assert classify(root, "push", base, head)["profile"] == "full"
    assert classify(root, "workflow_dispatch", base, head)["profile"] == "full"


@pytest.mark.parametrize(
    "damage",
    [
        "new",
        "delete",
        "rename",
        "mode",
        "symlink",
        "mixed-cache",
        "fixture",
        "graph-test",
        "unknown",
    ],
)
def test_inspection_unsafe_or_mixed_change_conservatively_falls_back(
    repository, damage
):
    root, _ = repository
    path = root / sorted(INSPECTION_SOURCES)[0]
    path.write_text("original inspection source\n")
    base = commit(root)
    path.write_text("changed inspection source\n")
    if damage == "delete":
        path.unlink()
    elif damage == "rename":
        path.rename(path.with_name("renamed.py"))
    elif damage == "mode":
        path.chmod(0o755)
    elif damage == "symlink":
        path.unlink()
        path.symlink_to("foreign")
    else:
        other = root / {
            "new": "src/schemii/common/new_inspection.py",
            "mixed-cache": CACHE_SOURCE,
            "fixture": "tests/inspection_fixtures.py",
            "graph-test": "tests/test_system_inspection.py",
            "unknown": "src/schemii/common/system_inspection.py",
        }.get(damage, "tests/new_helper.py")
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("another owner\n")
    assert local_selection.plan(root, base)["classification"]["profile"] == "full"
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


def test_inspection_direct_helper_only_keeps_complete_backend_test_profile():
    assert select_paths([("M", [INSPECTION_TEST])]) == "backend-tests"
    assert (
        select_paths(
            [("M", [INSPECTION_TEST]), ("M", ["tests/test_route_inspection.py"])]
        )
        == "backend-tests"
    )
    for status in ("A", "D", "T", "R100"):
        assert select_paths([(status, [sorted(INSPECTION_SOURCES)[0]])]) == "full"


def test_inspection_local_plan_covers_owned_files_without_postgres():
    policy = coverage_policy(INSPECTION_PROFILE)
    assert PYTHON_PATHS[INSPECTION_PROFILE] == INSPECTION_PYTHON
    assert set(policy["python"]["files"]) == set(INSPECTION_PYTHON)
    assert policy["python"]["dynamic_file"] == INSPECTION_TEST
    for project in ("desktop-chromium", "android-chromium"):
        assert set(policy["browser"][project]["files"]) == set(policy["files"])
        assert policy["browser"][project]["shards"] == [policy["files"]]
        assert policy["browser"][project]["allowed_skips"] == []
    selected = commands(INSPECTION_PROFILE, "origin/main")
    assert selected[:3] == [
        ["npm", "test"],
        ["python", "scripts/check_python_quality.py", "origin/main"],
        ["python", "scripts/ci/python-tests.py", *INSPECTION_PYTHON],
    ]
    assert not any(
        "--backup" in argv or "tests/integration" in argv for argv in selected
    )


def passing_scope(profile, key):
    expected = expected_scope(profile, key)
    return {
        "profile": profile,
        "planned": sorted(expected),
        "observed": [
            {
                "test_id": test,
                "source_id": owner["source_id"],
                "outcome": "passed",
                "attempt": 0,
            }
            for test, owner in expected.items()
        ],
    }


@pytest.mark.parametrize(
    "profile,key",
    [
        (CACHE_PROFILE, ("python", "none", 0)),
        (CACHE_PROFILE, ("browser", "desktop-chromium", 1)),
        (INSPECTION_PROFILE, ("browser", "android-chromium", 1)),
    ],
)
def test_local_scope_requires_every_owned_case_from_its_source_on_first_attempt(
    profile, key
):
    scope = passing_scope(profile, key)
    assert valid_scope(profile, key, scope)
    case, *rest = scope["observed"]
    for change in ({"source_id": "f" * 64}, {"outcome": "skipped"}, {"attempt": 1}):
        assert not valid_scope(
            profile, key, {**scope, "observed": [{**case, **change}, *rest]}
        ), change
    retry = {**case, "attempt": 1}
    assert not valid_scope(profile, key, {**scope, "observed": [case, retry, *rest]})
    extra = {**case, "test_id": "f" * 64}
    assert not valid_scope(
        profile,
        key,
        {
            **scope,
            "planned": [*scope["planned"], extra["test_id"]],
            "observed": [*scope["observed"], extra],
        },
    )
    # Dropping a case from both sides of a receipt still violates the inventory.
    scope["planned"].remove(case["test_id"])
    scope["observed"] = rest
    assert not valid_scope(profile, key, scope)


def test_cache_browser_allows_the_declared_live_ai_skip():
    source = hashlib.sha256(b"tests/e2e/schemer-ai-live.spec.js").hexdigest()
    for shard in browser_shards(CACHE_PROFILE):
        key = ("browser", "desktop-chromium", shard)
        scope = passing_scope(CACHE_PROFILE, key)
        for case in scope["observed"]:
            if case["source_id"] == source:
                case["outcome"] = "skipped"
                assert valid_scope(CACHE_PROFILE, key, scope)
                return
    pytest.fail("No live AI case in the cache coverage policy")


def inspection_scope_with_new_helper(key):
    result = passing_scope(INSPECTION_PROFILE, key)
    test = hashlib.sha256(b"new helper discovered case").hexdigest()
    result["planned"] = sorted([*result["planned"], test])
    result["observed"].append(
        {
            "test_id": test,
            "source_id": hashlib.sha256(INSPECTION_TEST.encode()).hexdigest(),
            "outcome": "passed",
            "attempt": 0,
        }
    )
    return result


def test_inspection_dynamic_helper_plan_adds_complete_first_attempt_passes_only():
    key = ("python", "none", 0)
    scope = inspection_scope_with_new_helper(key)
    assert valid_scope(INSPECTION_PROFILE, key, scope)
    assert valid_scope(INSPECTION_PROFILE, key, passing_scope(INSPECTION_PROFILE, key))


@pytest.mark.parametrize(
    "damage",
    [
        "minimum",
        "missing-plan",
        "missing-attempt",
        "duplicate-plan",
        "duplicate-attempt",
        "unsorted",
        "skip",
        "failed",
        "retry",
        "foreign-source",
        "profile",
        "nonhash",
    ],
)
def test_inspection_dynamic_helper_scope_corruption_fails_closed(damage):
    key = ("python", "none", 0)
    scope = inspection_scope_with_new_helper(key)
    extra = scope["observed"][-1]
    if damage == "minimum":
        required = coverage_policy(INSPECTION_PROFILE)["python"]["files"][
            INSPECTION_TEST
        ][0]
        scope["planned"].remove(required)
        scope["observed"] = [
            value for value in scope["observed"] if value["test_id"] != required
        ]
    elif damage == "missing-plan":
        scope["planned"].remove(extra["test_id"])
    elif damage == "missing-attempt":
        scope["observed"].pop()
    elif damage == "duplicate-plan":
        scope["planned"].append(extra["test_id"])
    elif damage == "duplicate-attempt":
        scope["observed"].append(extra.copy())
    elif damage == "unsorted":
        scope["planned"].reverse()
    elif damage in {"skip", "failed"}:
        extra["outcome"] = "skipped" if damage == "skip" else "failed"
    elif damage == "retry":
        extra["attempt"] = 1
    elif damage == "foreign-source":
        extra["source_id"] = hashlib.sha256(
            b"tests/test_route_inspection.py"
        ).hexdigest()
    elif damage == "profile":
        scope["profile"] = CACHE_PROFILE
    else:
        scope["planned"][-1] = "not-a-hash"
    assert not valid_scope(INSPECTION_PROFILE, key, scope)


@pytest.mark.parametrize(
    "damage",
    [
        "missing-file",
        "extra-file",
        "empty-file",
        "skip",
        "dynamic-owner",
        "shards",
        "malformed-id",
        "profile",
    ],
)
def test_inspection_policy_corruption_is_rejected(monkeypatch, damage):
    policy = coverage_policy(INSPECTION_PROFILE)
    if damage == "missing-file":
        policy["python"]["files"].pop("tests/test_route_inspection.py")
    elif damage == "extra-file":
        policy["python"]["files"]["tests/foreign.py"] = ["f" * 64]
    elif damage == "empty-file":
        policy["python"]["files"][INSPECTION_TEST].clear()
    elif damage == "skip":
        policy["python"]["allowed_skips"] = [
            policy["python"]["files"][INSPECTION_TEST][0]
        ]
    elif damage == "dynamic-owner":
        policy["python"]["dynamic_file"] = "tests/test_route_inspection.py"
    elif damage == "shards":
        policy["browser"]["desktop-chromium"]["shards"] *= 2
    elif damage == "malformed-id":
        policy["python"]["files"][INSPECTION_TEST][0] = "not-a-test-id"
    else:
        policy["profile"] = CACHE_PROFILE
    monkeypatch.setattr("scripts.ci.test_selection.json.loads", lambda _: policy)
    with pytest.raises(ValueError):
        coverage_policy(INSPECTION_PROFILE)


@pytest.fixture
def native_document_repository(tmp_path):
    root = tmp_path / "repository"
    root.mkdir()
    git(root, "init", "--quiet", "--initial-branch=main")
    git(root, "config", "user.name", "Native documentation fixture")
    git(root, "config", "user.email", "native-docs@example.invalid")
    files = {
        NATIVE_SKILL: "---\nname: stock-t3-agents\ndescription: Native workflow instructions.\n---\n\nRead [the runbook](../../../testing/agents/README.md).\n",
        "testing/agents/README.md": "# Native agents\n\nRead [the skill](../../.agents/skills/stock-t3-agents/SKILL.md).\n",
        "testing/agents/browser.py": "# Native source fixture\n",
        ".codex/config.toml": "# Native configuration fixture\n",
        "testing/agents/notes.md": "# Unknown sibling\n",
        ".agents/skills/stock-t3-agents/NOTES.md": "# Unknown skill sibling\n",
        "docs/testing-feedback.md": "# Other documentation\n",
        "scripts/ci/test_selection.py": "# Shared policy fixture\n",
        "testing/harness/browser.mjs": "// Other owner fixture\n",
    }
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root, commit(root)


@pytest.mark.parametrize(
    "documents",
    [(NATIVE_SKILL,), ("testing/agents/README.md",), tuple(sorted(NATIVE_MARKDOWN))],
)
@pytest.mark.parametrize("with_native", [False, True])
def test_exact_native_document_companions_keep_pr_closure_and_markdown_descriptor(
    native_document_repository, documents, with_native
):
    root, base = native_document_repository
    assert NATIVE_MARKDOWN == {NATIVE_SKILL, "testing/agents/README.md"}
    for path in documents:
        (root / path).write_text(
            (root / path).read_text() + "\nReviewed instructions.\n"
        )
    if with_native:
        (root / "testing/agents/browser.py").write_text("# Updated native fixture\n")
        (root / ".codex/config.toml").write_text("# Updated native configuration\n")
    head = commit(root)
    manifest = classify(root, "pull_request", base, head)
    assert manifest["profile"] == "native" and manifest["lane"] == "source"
    assert manifest["markdown"] == sorted(documents)
    descriptor = root.parent / "classification.json"
    descriptor.write_text(json.dumps(manifest))
    assert load_classification(descriptor) == manifest
    selected = local_selection.plan(root, base)
    assert selected["commands"][1:] == commands("native", base)
    assert selected["commands"][0][2:-2] == ["--native-documents", *sorted(documents)]
    assert layers("native") == {"node", "static", "python"}
    assert PYTHON_PATHS["native"] == ("testing/agents",)
    assert classify(root, "push", base, head)["profile"] == "full"
    assert classify(root, "push", base, head)["markdown"] == sorted(documents)
    assert classify(root, "workflow_dispatch", base, head)["profile"] == "full"


@pytest.mark.parametrize("document", sorted(NATIVE_MARKDOWN))
@pytest.mark.parametrize("state", ["unstaged", "staged", "both"])
def test_proven_dirty_native_document_keeps_full_native_feedback_closure(
    native_document_repository, document, state
):
    root, base = native_document_repository
    path = root / document
    path.write_text(path.read_text() + "\nStaged instruction.\n")
    if state != "unstaged":
        git(root, "add", document)
    if state == "both":
        path.write_text(path.read_text() + "\nUnstaged instruction.\n")
    selected = local_selection.plan(root, base)
    assert selected["classification"]["profile"] == "native"
    assert selected["classification"]["scope"] == "local-worktree"
    assert selected["changed_paths"] == [document]
    assert selected["classification"]["markdown"] == [document]
    assert selected["commands"][1:] == commands("native", base)
    assert selected["commands"][0][2:-2] == ["--native-documents", document]
    assert selected["feedback"]["commands"] == selected["commands"]
    descriptor = root.parent / "dirty-classification.json"
    descriptor.write_text(json.dumps(selected["classification"]))
    with pytest.raises(ValueError):
        load_classification(descriptor)


@pytest.mark.parametrize(
    "other",
    [
        "testing/agents/notes.md",
        ".agents/skills/stock-t3-agents/NOTES.md",
        "docs/testing-feedback.md",
        "scripts/ci/test_selection.py",
        "testing/harness/browser.mjs",
    ],
)
def test_unknown_mixed_or_policy_document_companions_use_full(
    native_document_repository, other
):
    root, base = native_document_repository
    (root / NATIVE_SKILL).write_text(
        (root / NATIVE_SKILL).read_text() + "\nNative edit.\n"
    )
    (root / other).write_text((root / other).read_text() + "\nOther edit.\n")
    assert local_selection.plan(root, base)["classification"]["profile"] == "full"
    head = commit(root)
    manifest = classify(root, "pull_request", base, head)
    assert manifest["profile"] == "full" and manifest["lane"] == "source"
    assert manifest["markdown"] == [NATIVE_SKILL]


@pytest.mark.parametrize("document", sorted(NATIVE_MARKDOWN))
@pytest.mark.parametrize(
    "damage",
    [
        "new",
        "deleted",
        "renamed",
        "mode",
        "symlink",
        "untracked",
        "skip-worktree",
        "assume-unchanged",
        "file-mode-discovery",
        "symlink-discovery",
    ],
)
def test_unsafe_native_document_or_unproven_local_state_uses_full(
    native_document_repository, document, damage
):
    root, base = native_document_repository
    path = root / document
    text = path.read_text()
    if damage == "new":
        path.unlink()
        base = commit(root)
        path.write_text(text + "\nNew input.\n")
    elif damage == "deleted":
        path.unlink()
    elif damage == "renamed":
        path.rename(path.with_name("renamed.md"))
    elif damage == "mode":
        path.chmod(0o755)
    elif damage == "symlink":
        path.unlink()
        path.symlink_to("unowned-target.md")
    else:
        if damage in {"skip-worktree", "assume-unchanged"}:
            git(root, "update-index", "--" + damage, document)
        elif damage.endswith("discovery"):
            git(
                root,
                "config",
                "core.fileMode" if damage.startswith("file-mode") else "core.symlinks",
                "false",
            )
        path.write_text(text + "\nChanged instruction.\n")
        if damage == "untracked":
            (path.parent / "new-sibling.md").write_text("# Unknown input\n")
    assert local_selection.plan(root, base)["classification"]["profile"] == "full"
    if damage in {"new", "deleted", "renamed", "mode", "symlink"}:
        assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


@pytest.mark.parametrize("document", sorted(NATIVE_MARKDOWN))
@pytest.mark.parametrize("invocation", ["--feedback", "--run"])
@pytest.mark.parametrize("state", ["valid-native", "broken-native", "broken-full"])
def test_local_cli_executes_native_document_validation_first_and_stops_on_failure(
    native_document_repository, monkeypatch, document, invocation, state
):
    root, base = native_document_repository
    path = root / document
    path.write_text(
        path.read_text()
        + (
            "\nReviewed instruction.\n"
            if state == "valid-native"
            else "\n[Broken](absent.md)\n"
        )
    )
    if state == "broken-full":
        (root / "testing/harness/browser.mjs").write_text("// Mixed owner edit\n")
    selected = local_selection.plan(root, base)
    assert selected["classification"]["profile"] == (
        "full" if state == "broken-full" else "native"
    )
    assert selected["classification"]["schema"] == 1
    original_run = subprocess.run
    executed = []

    def run(argv, *, cwd, check, env):
        executed.append(argv)
        if len(executed) == 1:
            assert argv[0] == sys.executable
            assert argv[1:4] == [
                "scripts/ci/validate_reports.py",
                "--native-documents",
                document,
            ]
            # Execute the real cheap validator; spy on subsequent expensive layers.
            return original_run(
                [argv[0], "-S", str(ROOT / argv[1]), *argv[2:]],
                cwd=cwd,
                check=check,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(local_selection.subprocess, "run", run)
    monkeypatch.setattr(local_selection, "git", lambda *_: str(root).encode())
    monkeypatch.setattr(
        local_selection,
        "plan",
        lambda actual_root, actual_base: (
            selected
            if actual_root == root and actual_base == base
            else pytest.fail("Unexpected local plan")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["test-changes.py", "--base", base, invocation])
    assert local_selection.main() == (0 if state == "valid-native" else 1)
    receipt = json.loads(
        (root / ".schemii/test-selection/native-documents.json").read_text()
    )
    assert receipt["outcome"] == ("success" if state == "valid-native" else "failure")
    assert not (root / ".schemii/test-selection/classification.json").exists()
    if state == "valid-native":
        assert len(executed) == len(selected["commands"])
        assert executed[1:] == [
            [sys.executable, *argv[1:]] if argv[0] in {"python", "python3"} else argv
            for argv in commands("native", base)
        ]
    else:
        assert len(executed) == 1
