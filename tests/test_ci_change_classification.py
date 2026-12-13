"""A report shortcut must never hide a source change or absent required check."""

import json
import subprocess

import pytest

from scripts.ci.classify_changes import classify, load_classification, readme_index_only


REPORT = "docs/audits/2026-09-30-feedback-results.md"


def command(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def commit(root):
    command(root, "add", "--all")
    command(root, "commit", "--quiet", "-m", "owned classifier regression")
    return command(root, "rev-parse", "HEAD")


@pytest.fixture
def repository(tmp_path):
    command(tmp_path, "init", "--quiet", "--initial-branch=main")
    command(tmp_path, "config", "user.name", "CI classifier test")
    command(tmp_path, "config", "user.email", "ci-classifier@example.invalid")
    write(tmp_path, "README.md", "# Product\n\nOriginal contract.\n")
    write(tmp_path, REPORT, "# Feedback results\n\n[Product](../../README.md)\n")
    write(tmp_path, "src/app.py", "# source invariant\n")
    return tmp_path, commit(tmp_path)


@pytest.mark.parametrize(
    "path",
    [REPORT, "docs/audits/2026-09-30-new-report.md", "docs/browser-shard-balance.md"],
)
def test_selected_new_or_modified_reports_select_dependency_free_lane(repository, path):
    root, base = repository
    write(root, path, "# Measured report\n\nUpdated evidence.\n")
    result = classify(root, "pull_request", base, commit(root))
    assert result["valid"] and result["lane"] == "reports"
    assert result["reason"] == "verified-report-only" and result["markdown"] == [path]


@pytest.mark.parametrize(
    "path",
    [
        "AGENTS.md",
        "testing/agents/README.md",
        "testing/fixtures/results.md",
        "src/app.py",
        "migrations/001.sql",
        "pyproject.toml",
        "package-lock.json",
        "dev/schemii.toml",
        "start.sh",
        ".github/workflows/ci.yml",
        "new-path.txt",
        "docs/native-qa-acceptance.md",
        "docs/testing-feedback.md",
        "docs/audits/README.md",
        "docs/audits/nested/2026-09-30-report.md",
    ],
)
def test_unknown_source_contract_fixture_dependency_and_config_paths_select_full(
    repository, path
):
    root, base = repository
    write(root, path, "# Changed contract or source\n")
    result = classify(root, "pull_request", base, commit(root))
    assert result["valid"] and result["lane"] == "source"
    assert result["markdown"] == []


def test_report_and_source_in_same_change_select_full(repository):
    root, base = repository
    write(root, REPORT, "# New report\n")
    write(root, "src/app.py", "# broken invariant\n")
    result = classify(root, "pull_request", base, commit(root))
    assert result["lane"] == "source" and result["markdown"] == [REPORT]


@pytest.mark.parametrize("old", ["src/app.py", REPORT])
def test_renames_include_old_source_or_report_path_and_always_select_full(
    repository, old
):
    root, base = repository
    new = "docs/audits/2026-09-30-renamed-report.md"
    (root / new).parent.mkdir(parents=True, exist_ok=True)
    command(root, "mv", old, new)
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


@pytest.mark.parametrize("path", [REPORT, "src/app.py", "README.md"])
def test_deletion_cannot_enter_report_shortcut(repository, path):
    root, base = repository
    (root / path).unlink()
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


@pytest.mark.parametrize("kind", ["executable", "symlink", "mode-change"])
def test_markdown_extension_does_not_hide_executable_or_symlink_change(
    repository, kind
):
    root, base = repository
    path = root / (
        REPORT if kind == "mode-change" else "docs/audits/2026-09-30-program.md"
    )
    if kind == "symlink":
        path.symlink_to("../../src/app.py")
    else:
        path.write_text("# Executable report\n")
        path.chmod(0o755)
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


def test_pr_uses_fork_base_and_excludes_unrelated_new_main_source(repository):
    root, fork = repository
    command(root, "checkout", "--quiet", "-b", "report")
    write(root, REPORT, "# PR report\n")
    head = commit(root)
    command(root, "checkout", "--quiet", "main")
    write(root, "src/app.py", "# unrelated main advance\n")
    base = commit(root)
    result = classify(root, "pull_request", base, head)
    assert result["lane"] == "reports" and result["comparison_base"] == fork


def test_pr_retains_earlier_source_commits_when_last_commit_is_report(repository):
    root, base = repository
    write(root, "src/app.py", "# earlier source change\n")
    commit(root)
    write(root, REPORT, "# Final report commit\n")
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


@pytest.mark.parametrize("base", ["", "0" * 40, "f" * 40, "HEAD~1", None])
def test_invalid_or_unavailable_comparison_fails_closed(repository, base):
    root, head = repository
    result = classify(root, "pull_request", base, head)
    assert result["lane"] == "source" and result["valid"] is False


def test_empty_comparison_selects_full(repository):
    root, head = repository
    assert classify(root, "pull_request", head, head)["profile"] == "full"


def index(text="Measured results", target=REPORT):
    return f"\n## Reports\n\n- [{text}]({target})\n"


def test_readme_only_appended_report_index_selects_shortcut(repository):
    root, base = repository
    original = (root / "README.md").read_text()
    write(root, "README.md", original + index())
    result = classify(root, "pull_request", base, commit(root))
    assert result["lane"] == "reports"
    assert set(result["markdown"]) == {"README.md", REPORT}
    assert readme_index_only(
        original + index(), original + index("Updated report label")
    )


def test_missing_or_executable_index_target_cannot_claim_verified_reports(repository):
    root, base = repository
    original = (root / "README.md").read_text()
    write(
        root, "README.md", original + index(target="docs/audits/2026-09-30-missing.md")
    )
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"
    (root / REPORT).chmod(0o755)
    base = commit(root)
    write(root, "README.md", original + index())
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda text: text.replace("Original contract.", "Altered runtime contract."),
        lambda text: text + "\nThis report changes startup behavior.\n",
        lambda text: text.replace(REPORT, "start.sh"),
        lambda text: text.replace("## Reports", "## Reports\n\n## Reports"),
        lambda text: text + "- [Unknown](docs/unknown.md)\n",
    ],
)
def test_non_index_readme_edits_or_nonreport_index_targets_select_full(
    repository, mutation
):
    root, base = repository
    text = (root / "README.md").read_text() + index()
    write(root, "README.md", mutation(text))
    assert classify(root, "pull_request", base, commit(root))["profile"] == "full"


@pytest.mark.parametrize(
    "mutation",
    [
        {"lane": "reports", "profile": "reports", "valid": False},
        {"lane": "reports", "profile": "reports", "reason": "unknown"},
        {"lane": "reports", "profile": "reports", "markdown": []},
        {"lane": "reports", "profile": "reports", "markdown": ["AGENTS.md"]},
        {"markdown": ["../outside.md"]},
        {"markdown": ["report.md\nsecret.md"]},
        {"schema": True},
    ],
)
def test_malformed_or_unproven_classification_receipt_is_rejected(tmp_path, mutation):
    path = tmp_path / "classification.json"
    value = {
        "schema": 2,
        "lane": "reports",
        "profile": "reports",
        "valid": True,
        "reason": "verified-report-only",
        "base": "a" * 40,
        "head": "b" * 40,
        "comparison_base": "a" * 40,
        "markdown": [REPORT],
        **mutation,
    }
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="classification"):
        load_classification(path)
