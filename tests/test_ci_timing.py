"""Public timing must detect retries/incompleteness without copying fixture secrets."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts.ci.summary import summarize, valid
from scripts.ci.test_selection import (
    INSPECTION_PROFILE,
    INSPECTION_PYTHON,
    INSPECTION_TEST,
    expected_scope,
)


ROOT = Path(__file__).resolve().parents[1]
SECRET = "PLANTED_PASSWORD_TOKEN_AUTHORIZATION_cookie_7ce19"
META = {
    "schema": 1,
    "source_sha": "a" * 40,
    "run_id": 1,
    "run_attempt": 1,
    "lane": "browser",
    "project": "desktop-chromium",
    "shard": 1,
}


def record(kind, **values):
    return {**META, "kind": kind, **values}


def attempt(index, outcome):
    return record(
        "attempt",
        test_id="1" * 64,
        source_id="2" * 64,
        source_line=1,
        attempt=index,
        outcome=outcome,
        skip="declared-or-runtime" if outcome == "skipped" else "none",
        setup_ms=2,
        execution_ms=3,
        teardown_ms=1,
    )


def records(*attempts):
    return [
        record("start", planned=1),
        record("plan", test_id="1" * 64),
        *attempts,
        record("end", outcome="passed", wall_ms=7),
    ]


def test_retry_recovery_retains_failed_attempt_and_first_attempt_denominator():
    result = summarize(records(attempt(0, "failed"), attempt(1, "passed")))
    assert result["complete"] is True
    assert result["retry_recovered"] == result["first_attempt_failures"] == 1
    assert result["first_attempt_pass_rate"] == 0
    assert result["attempt_outcomes"]["failed"] == 1
    assert result["attempts"] == 2


@pytest.mark.parametrize(
    "outcome,eligible,complete",
    [
        ("passed", 1, True),
        ("failed", 1, True),
        ("skipped", 0, True),
        ("cancelled", 0, False),
        ("not-run", 0, False),
        ("timed-out", 1, True),
    ],
)
def test_outcomes_remain_distinct(outcome, eligible, complete):
    result = summarize(records(attempt(0, outcome)))
    assert result["attempt_outcomes"][outcome] == 1
    assert result["first_attempt_eligible"] == eligible
    assert result["complete"] is complete


def test_missing_footer_or_missing_planned_test_is_incomplete():
    assert summarize(records(attempt(0, "passed"))[:-1])["complete"] is False
    assert summarize(records())["missing"] == 1


@pytest.mark.parametrize(
    "terminal", ["cancelled", "timed-out", "collection-error", "error"]
)
@pytest.mark.parametrize("observed_pass", [True, False])
def test_terminal_shutdown_cannot_be_overridden_by_passes_or_empty_inventory(
    terminal, observed_pass
):
    evidence = (
        records(attempt(0, "passed"))
        if observed_pass
        else [record("start", planned=0), record("end", outcome="passed", wall_ms=7)]
    )
    evidence[-1]["outcome"] = terminal
    result = summarize(evidence)
    assert result["outcome"] == terminal
    assert result["complete"] is False
    assert result["first_attempt_passes"] == int(observed_pass)


def test_zero_collected_tests_do_not_establish_complete_acceptance():
    for terminal in ("passed", "failed"):
        assert (
            summarize(
                [record("start", planned=0), record("end", outcome=terminal, wall_ms=1)]
            )["complete"]
            is False
        )


@pytest.mark.parametrize(
    "field",
    ["title", "errors", "stdout", "attachments", "cookies", "Authorization", "fixture"],
)
def test_public_schema_rejects_every_unapproved_field(field):
    unsafe = attempt(0, "failed")
    unsafe[field] = SECRET
    assert valid(unsafe) is False
    with pytest.raises(ValueError, match="schema"):
        summarize(records(unsafe))


def test_public_schema_rejects_secret_identity_or_skip_metadata_and_nonfinite_duration():
    for field, value in [
        ("test_id", SECRET),
        ("source_id", SECRET),
        ("project", SECRET),
        ("skip", SECRET),
        ("execution_ms", float("nan")),
    ]:
        unsafe = attempt(0, "passed")
        unsafe[field] = value
        assert valid(unsafe) is False


@pytest.mark.parametrize(
    "field,digits", [("source_sha", 40), ("test_id", 64), ("source_id", 64)]
)
def test_numeric_hash_lookalikes_do_not_bypass_public_identity_types(field, digits):
    unsafe = attempt(0, "passed")
    unsafe[field] = int("1" * digits)
    assert valid(unsafe) is False
    with pytest.raises(ValueError, match="schema"):
        summarize(records(unsafe))


def test_duplicate_or_missing_retry_index_is_not_complete_evidence():
    for values in [
        (attempt(0, "failed"), attempt(0, "passed")),
        (attempt(1, "passed"),),
    ]:
        with pytest.raises(ValueError, match="attempt"):
            summarize(records(*values))


@pytest.mark.parametrize(
    "order",
    [
        (1, 0, 2, 3),  # late start
        (0, 2, 1, 3),  # attempt before its plan
        (0, 1, 3, 2),  # attempt after footer
        (0, 3, 1),  # plan after footer, even for an incomplete stream
        (0, 1, 0, 2, 3),
        (0, 1, 1, 2, 3),
        (0, 1, 2, 3, 3),
    ],
)
def test_timing_requires_ordered_lifecycle_even_for_partial_evidence(order):
    raw = records(attempt(0, "passed"))
    with pytest.raises(ValueError):
        summarize([raw[i] for i in order])


@pytest.mark.parametrize("outcome", ["passed", "skipped", "cancelled", "not-run"])
def test_only_failures_and_timeouts_can_be_retried(outcome):
    with pytest.raises(ValueError, match="attempt"):
        summarize(records(attempt(0, outcome), attempt(1, "failed")))


def test_retry_must_stay_with_its_case_and_cannot_continue_past_recovery():
    failed, recovered = attempt(0, "failed"), attempt(1, "passed")
    for change in ({"source_id": "3" * 64}, {"source_line": 2}):
        with pytest.raises(ValueError, match="attempt"):
            summarize(records(failed, recovered | change))
    with pytest.raises(ValueError, match="attempt"):
        summarize(records(failed, recovered, attempt(2, "passed")))


def test_node_can_plan_more_cases_after_observing_an_attempt():
    start, plan, first, end = records(attempt(0, "passed"))
    second = {"test_id": "3" * 64}
    raw = [start | {"planned": None}, plan, first, plan | second, first | second, end]
    node = [dict(value, lane="node", project="none", shard=0) for value in raw]
    result = summarize(node)
    assert result["complete"] and result["first_attempt_passes"] == 2
    partial = summarize(node[:-2])
    assert not partial["complete"] and partial["missing"] == 1
    assert partial["first_attempt_passes"] == 1 and partial["wall_ms"] is None
    with pytest.raises(ValueError):
        summarize([*node[:3], node[4], node[3], node[5]])
    with pytest.raises(ValueError, match="late timing plan"):
        summarize(raw)


def test_timeout_retry_preserves_other_case_and_first_attempt_denominator():
    start, plan, first, end = records(attempt(0, "timed-out"))
    other = {"test_id": "3" * 64}
    raw = [
        start | {"planned": 2},
        plan,
        plan | other,
        first,
        attempt(0, "passed") | other,
        attempt(1, "passed"),
        end,
    ]
    result = summarize(raw)
    assert result["complete"] and result["attempts"] == 3
    assert result["first_attempt_pass_rate"] == 0.5
    assert result["retry_recovered"] == result["first_attempt_failures"] == 1


def run_pytest(tmp_path, source, extra_files=None, options=()):
    test_file = tmp_path / "test_synthetic.py"
    test_file.write_text(source)
    for name, content in (extra_files or {}).items():
        (tmp_path / name).write_text(content)
    timing_file = tmp_path / "timing.jsonl"
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}",
        # These synthetic cases exercise this explicit plugin and pytest's own
        # lifecycle, independently of unrelated installed developer plugins.
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "CI_TELEMETRY_FILE": str(timing_file),
        "CI_TELEMETRY_LANE": "python",
        "CI_TELEMETRY_SHA": "a" * 40,
        "CI_TELEMETRY_RUN_ID": "1",
        "CI_TELEMETRY_RUN_ATTEMPT": "1",
        "SECRET_SENTINEL": SECRET,
    }
    target = tmp_path if extra_files else test_file
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "scripts.ci.pytest_timing",
            *options,
            str(target),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    output = timing_file.read_text()
    assert SECRET not in output
    return result, [json.loads(line) for line in output.splitlines()]


def test_real_pytest_setup_body_teardown_and_skip_emit_once_without_secrets(tmp_path):
    result, evidence = run_pytest(
        tmp_path,
        f'''
import pytest
import time
@pytest.fixture
def costly():
    time.sleep(0.01)
    yield "{SECRET}"
    time.sleep(0.01)
def test_pass(costly):
    assert costly
def test_fail():
    assert False, "{SECRET}"
@pytest.mark.skip(reason="{SECRET}")
def test_skip():
    pass
''',
    )
    assert result.returncode == 1
    summary = summarize(evidence)
    assert summary["collected"] == summary["attempts"] == 3
    assert (
        summary["attempt_outcomes"]["passed"]
        == summary["attempt_outcomes"]["failed"]
        == summary["attempt_outcomes"]["skipped"]
        == 1
    )
    passed = next(
        value
        for value in evidence
        if value["kind"] == "attempt" and value["outcome"] == "passed"
    )
    assert passed["setup_ms"] >= 10 and passed["teardown_ms"] >= 10
    assert summary["complete"] is True


def test_real_pytest_keyboard_interrupt_preserves_cancelled_and_unstarted(tmp_path):
    result, evidence = run_pytest(
        tmp_path,
        """
def test_pass():
    pass
def test_interrupt():
    raise KeyboardInterrupt()
def test_unstarted():
    pass
""",
    )
    assert result.returncode == 2
    summary = summarize(evidence)
    assert summary["collected"] == summary["attempts"] == 3
    assert summary["attempt_outcomes"]["cancelled"] == 2
    assert summary["complete"] is False


@pytest.mark.parametrize(
    "valid_file,continue_after_error", [(False, False), (True, False), (True, True)]
)
def test_real_pytest_import_failure_is_collection_error_with_no_secret_output(
    tmp_path, valid_file, continue_after_error
):
    extras = {"test_valid.py": "def test_valid():\n    pass\n"} if valid_file else None
    result, evidence = run_pytest(
        tmp_path,
        f"import nonexistent_schemii_telemetry_repro_module  # {SECRET}\n",
        extra_files=extras,
        options=("--continue-on-collection-errors",) if continue_after_error else (),
    )
    assert result.returncode == (1 if continue_after_error else 2)
    summary = summarize(evidence)
    assert summary["outcome"] == "collection-error"
    assert summary["complete"] is False
    assert summary["collected"] == int(valid_file)
    assert summary["attempt_outcomes"]["cancelled"] == 0
    assert summary["attempt_outcomes"]["passed"] == int(continue_after_error)
    assert summary["attempt_outcomes"]["not-run"] == int(
        valid_file and not continue_after_error
    )


def test_real_pytest_stop_after_last_pass_remains_cancelled_and_incomplete(tmp_path):
    result, evidence = run_pytest(
        tmp_path,
        f'''
def test_last_pass(request):
    assert 1 == 1
    request.session.shouldstop = "{SECRET}"
''',
    )
    assert result.returncode == 2
    summary = summarize(evidence)
    assert summary["collected"] == summary["attempt_outcomes"]["passed"] == 1
    assert summary["attempt_outcomes"]["cancelled"] == 0
    assert summary["outcome"] == "cancelled" and summary["complete"] is False


@pytest.mark.parametrize(
    "broken_import,absolute_paths", [(True, False), (True, True), (False, False)]
)
def test_real_node_file_failure_is_incomplete_without_hiding_ordinary_test_failure(
    tmp_path, broken_import, absolute_paths
):
    (tmp_path / "good.mjs").write_text(
        "import {test} from 'node:test'; test('valid', () => {});\n"
    )
    broken = (
        f"import 'nonexistent_schemii_telemetry_repro_module'; // {SECRET}\n"
        if broken_import
        else (
            f"import {{test}} from 'node:test'; test('failure', () => {{ throw Error('{SECRET}'); }});\n"
        )
    )
    (tmp_path / "broken.mjs").write_text(broken)
    output = tmp_path / "node.jsonl"
    paths = [
        str(tmp_path / name) if absolute_paths else name
        for name in ("good.mjs", "broken.mjs")
    ]
    result = subprocess.run(
        [
            "node",
            "--test",
            "--test-reporter=" + str(ROOT / "scripts/ci/node-reporter.mjs"),
            "--test-reporter-destination=" + str(output),
            *paths,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1 and SECRET not in output.read_text()
    summary = summarize([json.loads(line) for line in output.read_text().splitlines()])
    assert summary["collected"] == summary["attempts"] == (1 if broken_import else 2)
    assert summary["attempt_outcomes"]["passed"] == 1
    assert summary["attempt_outcomes"]["failed"] == int(not broken_import)
    assert summary["outcome"] == ("error" if broken_import else "failed")
    assert summary["complete"] is (not broken_import)


def test_real_playwright_runner_retry_pass_failure_skip_and_safe_public_output(
    tmp_path,
):
    if not (ROOT / "node_modules/@playwright/test/cli.js").exists():
        pytest.skip(
            "Playwright reporter verification needs npm ci; no application or browser is started"
        )
    config = tmp_path / "playwright.config.mjs"
    config.write_text(
        "export default "
        + json.dumps(
            {
                "testDir": str(tmp_path),
                "workers": 1,
                "retries": 1,
                "outputDir": str(tmp_path / "results"),
                "reporter": [[str(ROOT / "scripts/ci/playwright-reporter.mjs")]],
                "projects": [{"name": "desktop-chromium"}],
                "shard": {"current": 1, "total": 1},
            }
        )
        + ";"
    )
    (tmp_path / "synthetic.spec.mjs").write_text(f"""
import {{ test, expect }} from '{ROOT}/node_modules/@playwright/test/index.mjs';
test.beforeEach(async () => {{ await new Promise(resolve => setTimeout(resolve, 10)); }});
test.afterEach(async () => {{ await new Promise(resolve => setTimeout(resolve, 10)); }});
test('retry {SECRET}', async ({{}}, info) => {{ expect(info.retry, '{SECRET}').toBe(1); }});
test('pass {SECRET}', async () => {{ expect(1).toBe(1); }});
test('fail {SECRET}', async () => {{ expect(false, '{SECRET}').toBe(true); }});
test.skip('skip {SECRET}', async () => {{}});
""")
    output = tmp_path / "browser.jsonl"
    env = {**os.environ, "CI_TELEMETRY_FILE": str(output)}
    result = subprocess.run(
        [
            "node",
            str(ROOT / "node_modules/@playwright/test/cli.js"),
            "test",
            "--config",
            str(config),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert SECRET not in output.read_text()
    summary = summarize([json.loads(line) for line in output.read_text().splitlines()])
    assert summary["complete"] is True
    assert summary["collected"] == 4 and summary["attempts"] == 6
    assert summary["retry_recovered"] == 1
    assert (
        summary["first_attempt_eligible"] == 3 and summary["first_attempt_passes"] == 1
    )
    assert (
        summary["attempt_outcomes"]["failed"] == 3
        and summary["attempt_outcomes"]["skipped"] == 1
    )
    assert summary["phase_totals_ms"]["setup_ms"] >= 50
    assert summary["phase_totals_ms"]["teardown_ms"] >= 50


def test_real_playwright_global_teardown_error_keeps_passing_receipt_but_is_incomplete(
    tmp_path,
):
    if not (ROOT / "node_modules/@playwright/test/cli.js").exists():
        pytest.skip(
            "Playwright reporter verification needs npm ci; no application or browser is started"
        )
    teardown = tmp_path / "global-teardown.mjs"
    teardown.write_text(
        f"export default async () => {{ throw new Error('{SECRET}'); }};\n"
    )
    config = tmp_path / "playwright.config.mjs"
    config.write_text(
        "export default "
        + json.dumps(
            {
                "testDir": str(tmp_path),
                "outputDir": str(tmp_path / "results"),
                "workers": 1,
                "globalTeardown": str(teardown),
                "reporter": [[str(ROOT / "scripts/ci/playwright-reporter.mjs")]],
                "projects": [{"name": "desktop-chromium"}],
                "shard": {"current": 1, "total": 1},
            }
        )
        + ";"
    )
    (tmp_path / "synthetic.spec.mjs").write_text(f"""
import {{ test, expect }} from '{ROOT}/node_modules/@playwright/test/index.mjs';
test('valid', async () => {{ expect(1).toBe(1); }});
""")
    output = tmp_path / "browser.jsonl"
    result = subprocess.run(
        [
            "node",
            str(ROOT / "node_modules/@playwright/test/cli.js"),
            "test",
            "--config",
            str(config),
        ],
        cwd=tmp_path,
        env={**os.environ, "CI_TELEMETRY_FILE": str(output)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 1 and SECRET not in output.read_text()
    summary = summarize([json.loads(line) for line in output.read_text().splitlines()])
    assert summary["attempts"] == summary["attempt_outcomes"]["passed"] == 1
    assert summary["outcome"] == "error" and summary["complete"] is False


def inspection_runner():
    spec = importlib.util.spec_from_file_location(
        "inspection_python_runner", ROOT / "scripts/ci/python-tests.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "selectors,addopts",
    [
        (INSPECTION_PYTHON[:-1], ""),
        ((*INSPECTION_PYTHON[:-1], INSPECTION_PYTHON[-1] + "::test_filtered"), ""),
        ((*INSPECTION_PYTHON, "-k", "one"), ""),
        (INSPECTION_PYTHON, "-k one"),
        (INSPECTION_PYTHON, "--deselect=tests/test_source_inspection.py::test_new"),
    ],
)
def test_inspection_python_runner_rejects_filtered_or_partial_acceptance_before_execution(
    tmp_path, monkeypatch, selectors, addopts
):
    module = inspection_runner()

    def forbidden(*args, **kwargs):
        raise AssertionError("Filtered selection started a child")

    monkeypatch.setattr(module.subprocess, "Popen", forbidden)
    assert (
        module.run(
            selectors,
            root=tmp_path,
            environment={
                "CI_TEST_PROFILE": INSPECTION_PROFILE,
                "PYTEST_ADDOPTS": addopts,
            },
        )
        == 4
    )


def test_inspection_python_runner_keeps_installed_four_and_whole_dynamic_helper_groups(
    tmp_path,
):
    module = inspection_runner()
    for file in INSPECTION_PYTHON:
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_owned_whole_file(): pass\n")
    groups = module.partitions(tmp_path, INSPECTION_PYTHON)
    assert len(groups) == 2 and set(groups[0]) == set(module.INSPECTION)
    assert INSPECTION_PYTHON[0] in groups[1]
    selected = [
        item for group in groups for item in group if not item.startswith("--ignore=")
    ]
    assert sorted(selected) == sorted(INSPECTION_PYTHON) and all(
        "::" not in item for item in selected
    )


@pytest.mark.parametrize("outcome", ["passed", "failed", "skipped"])
def test_inspection_python_runner_retains_complete_original_evidence_before_acceptance(
    tmp_path, monkeypatch, outcome
):
    module = inspection_runner()
    environment = {
        "CI_TEST_PROFILE": INSPECTION_PROFILE,
        "CI_TELEMETRY_FILE": str(tmp_path / "published.jsonl"),
        "CI_TELEMETRY_SHA": "a" * 40,
        "CI_TELEMETRY_RUN_ID": "1",
        "CI_TELEMETRY_RUN_ATTEMPT": "1",
    }
    meta = module.expected_metadata(environment)
    inventory = expected_scope(INSPECTION_PROFILE, ("python", "none", 0))
    extra = hashlib.sha256(
        b"tests/test_source_inspection.py::test_new_case"
    ).hexdigest()
    inventory[extra] = {
        "source_id": hashlib.sha256(INSPECTION_TEST.encode()).hexdigest(),
        "allow_skip": False,
    }
    planned = sorted(inventory)
    original = [
        {**meta, "kind": "start", "planned": len(planned)},
        *({**meta, "kind": "plan", "test_id": test} for test in planned),
        *(
            {
                **meta,
                "kind": "attempt",
                "test_id": test,
                "source_id": inventory[test]["source_id"],
                "source_line": 1,
                "attempt": 0,
                "outcome": outcome if test == extra else "passed",
                "skip": "declared-or-runtime"
                if test == extra and outcome == "skipped"
                else "none",
                "setup_ms": 1,
                "execution_ms": 1,
                "teardown_ms": 1,
            }
            for test in planned
        ),
        {
            **meta,
            "kind": "end",
            "outcome": "failed" if outcome == "failed" else "passed",
            "wall_ms": 0,
        },
    ]
    original_jsonl = "".join(
        json.dumps(value, separators=(",", ":")) + "\n" for value in original
    )
    private_directories = []

    def completed_partition(*args, **kwargs):
        receipt = Path(kwargs["env"]["CI_TELEMETRY_FILE"])
        private_directories.append(receipt.parent)
        receipt.write_text(original_jsonl)
        return SimpleNamespace(pid=123456)

    monkeypatch.setattr(module, "partitions", lambda root, selectors: [list(selectors)])
    monkeypatch.setattr(module.subprocess, "Popen", completed_partition)
    monkeypatch.setattr(module, "birth_tick", lambda pid: None)
    monkeypatch.setattr(module.os, "waitid", lambda *args: object())
    monkeypatch.setattr(
        module, "stop_children", lambda children, requested: [int(outcome == "failed")]
    )
    monkeypatch.setattr(module.time, "perf_counter", lambda: 0)
    status = module.run(
        INSPECTION_PYTHON,
        root=tmp_path,
        environment=environment,
        temporary_parent=tmp_path,
    )

    output = Path(environment["CI_TELEMETRY_FILE"])
    assert output.exists(), "A complete original receipt was discarded"
    assert [json.loads(line) for line in output.read_text().splitlines()] == original
    assert output.read_text().splitlines()[1:-1] == original_jsonl.splitlines()[1:-1]
    assert status == (0 if outcome == "passed" else 1)
    assert summarize(original)["complete"] is True
    assert private_directories and all(
        not directory.exists() for directory in private_directories
    )
