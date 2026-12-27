"""Run local checks selected by the diff. Manual QA uses ./test.sh."""

import argparse
import ast
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from functools import partial
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from guardrails import FILE_LIMIT, REGISTRY, SOURCE
from guardrails import check_imports, fixed_entries, is_test


def run(command, *, capture=False, env=None, stdout=None, pass_fds=()):
    # Kill the whole check, including children holding pipes open, on timeout.
    with subprocess.Popen(
        command,
        start_new_session=True,
        stdout=subprocess.PIPE if capture else stdout,
        pass_fds=pass_fds,
        env=env,
    ) as process:
        try:
            output, _ = process.communicate()
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)
        return output


def git(*args):
    return os.fsdecode(run(["git", *args], capture=True))


def git_paths(command, *options):
    return {Path(p) for p in git(command, "-z", *options).split("\0") if p}


def check_sizes(files, base):
    for path in files:
        lines = len(path.read_bytes().splitlines())
        if lines <= FILE_LIMIT:
            continue
        limit = FILE_LIMIT
        if git("ls-tree", base, "--", str(path)):
            previous = run(["git", "cat-file", "blob", f"{base}:{path}"], capture=True)
            limit = max(limit, len(previous.splitlines()))
        if lines > limit:
            raise ValueError(f"{path}: {lines} lines, maximum {limit}")


def offline(command, *, stdout=None):
    # Never load a deployment's database settings or credentials for a smoke check.
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCHEMII_")}
    env.update(
        PYTHONPATH=str(Path("src").resolve()),
        SCHEMII_DEPLOYMENT_MODE="local-development",
        SCHEMII_TARGET_EGRESS_MODE="internal-only",
        SCHEMII_ALLOWED_TARGET_HOSTS="localhost",
        SCHEMII_STORAGE_MODE="memory",
    )
    run(command, env=env, stdout=stdout)


UI_PATHS = {
    "src/schemii/common/api/middleware.py",
    "src/schemii/common/ai/prototype.py",
    "dev/instances.sh",
    "testing/artisan.mjs",
    "testing/artisan.sh",
    "testing/supervise.sh",
}
DEPENDENCIES = {
    "pyproject.toml",
    "constraints.docker.txt",
    "package.json",
    "package-lock.json",
    "Dockerfile",
}
DRILL_TEST = "testing/schemer-drill.test.js"
DRILL_TEMPLATE = ".agent-sandbox/templates/schemer-cache.json"
SHARED_WEB = ("src/schemii/schemoo/web/", "src/schemii/common/web/")


def select_suites(changed, new, base):
    # Selection uses all names, even removed paths and non-source assets.
    ui, adapters, drill = [], [], []
    for path in sorted(changed):
        if path.suffix.lower() in {".md", ".rst"}:
            continue
        name = str(path)
        if (
            name in {DRILL_TEST, DRILL_TEMPLATE, "package.json"}
            or name.startswith("src/schemii/schemer/")
            or (path.suffix == ".js" and name.startswith(SHARED_WEB))
        ):
            drill.append(name)
        if name in UI_PATHS or (
            path.is_relative_to("src/schemii")
            and ("web" in path.parts or path.name == "frontend.py")
        ):
            ui.append(name)
        # Avoid selecting Artisan for unrelated backend wiring in main.py.
        if name == "src/schemii/main.py" and (
            path in new
            or git(
                "diff",
                "--name-only",
                "--no-renames",
                r"-Gfrontend|_IMPORT_MAP|install_api_middleware|\.mount\(",
                base,
                "--",
                name,
            )
        ):
            ui.append(name)
        if (
            path.suffix in {".py", ".pyi", ".sql"}
            or "migrations" in path.parts
            or path.name in DEPENDENCIES
            or name in {"start.sh", "testing/supervise.sh"}
            or name.startswith(("testing/adapters", "dev/sqlite-", "dev/compose."))
        ):
            adapters.append(name)
    return {
        name: paths
        for name, paths in (("artisan", ui), ("adapters", adapters), ("drill", drill))
        if paths
    }


def source_identity():
    script = (
        "import {sourceIdentity} from './testing/harness/deployment.mjs';"
        "console.log(JSON.stringify(sourceIdentity(process.cwd())))"
    )
    return json.loads(run(["node", "--input-type=module", "-e", script], capture=True))


def unique_fields(items):
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("Duplicate field in suite report")
    return fields


def read_record(line):
    try:
        data = json.loads(line, object_pairs_hook=unique_fields)
        json.dumps(data, allow_nan=False)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def record_suite(name, lines, report):
    summary: dict = {"cleanup": "unverified"}
    report["suites"][name] = summary
    if name == "drill":
        # Node counts an empty file as a passing case named after the file.
        tap = [os.fsdecode(line).rstrip() for line in lines]
        results = [s for s in tap if s.startswith(("ok ", "not ok "))]
        filename = Path(DRILL_TEST).name
        cases = []
        for result in results:
            title = result.partition(" - ")[2]
            if title and Path(title).name != filename and " # " not in title:
                cases.append(title)
        passed = (
            len(cases) == 1
            and results == [f"ok 1 - {cases[0]}"]
            and {"1..1", "# tests 1", "# pass 1", "# skipped 0", "# todo 0"} <= set(tap)
        )
        if not passed:
            print(*tap, sep="\n", file=sys.stderr)
        summary.update(
            suite=name, cleanup="not_required", cases=cases, tests_run=len(cases)
        )
        summary["status"] = "passed" if passed else "failed"
        report["tests_run"] += len(cases)
        return
    records = [read_record(line) for line in lines]
    # Only the launcher's separate, final record confirms retirement.
    cleanup = {"cleanup": "passed"}
    if records and records[-1] == cleanup:
        summary.update(records.pop())
    elif name == "adapters" and len(records) == 2:
        # A damaged retirement record cannot invalidate completed case timings.
        records.pop()
    if name == "artisan":
        views = [
            event["view"]
            for event in records
            if event.keys() == {"view"} and isinstance(event["view"], str)
        ]
        report["tests_run"] += len(views)
        summary.update(suite=name, status="failed", tests_run=len(views), views=views)
        if len(records) == len(views) + 1 and records[-1] == {
            "suite": name,
            "status": "passed",
        }:
            summary["status"] = "passed"
        return
    if len(records) != 1 or records[0].get("suite") != name:
        return
    data = records[0]
    timings = data.get("timings_ms")
    if not isinstance(timings, dict) or not all(
        isinstance(t, dict) for t in timings.values()
    ):
        return
    counts = {engine: len(times) for engine, times in timings.items()}
    summary.update(
        cases=list(next(iter(timings.values()), {})),
        engines=counts,
        tests_run=sum(counts.values()),
    )
    report["tests_run"] += summary["tests_run"]
    if not data.keys() - {"suite", "status", "timings_ms", "error", "lines"}:
        summary.update(data)


def validate_summary(name, summary):
    if (
        summary.get("suite") != name
        or summary.get("status") != "passed"
        or summary.get("cleanup") != ("not_required" if name == "drill" else "passed")
        or summary.get("skipped", 0) != 0
        or "error" in summary
    ):
        raise ValueError(f"{name}: missing or failed suite or cleanup report")
    if name == "drill":
        if len(summary["cases"]) != 1 or summary["tests_run"] != 1:
            raise ValueError("Missing viewer drill execution")
        return
    if name == "artisan":
        views = summary.get("views")
        expected = {
            f"{width}-{page}"
            for width in (390, 1440)
            for page in (
                "login account welcome workspaces connections sql schemoo schemer "
                "grants working-design working-rebuild working-import file-plan"
            ).split()
        }
        if (
            not isinstance(views, list)
            or len(views) != len(expected)
            or type(summary.get("tests_run")) is not int
            or summary["tests_run"] != len(views)
            or set(views) != expected
        ):
            raise ValueError(f"Artisan did not report all {len(expected)} views")
        return
    entries = fixed_entries(REGISTRY, ast.parse(REGISTRY.read_bytes()))
    required = {
        ast.literal_eval(kw.value)
        for entry in entries
        for kw in entry.keywords
        if kw.arg == "name"
    }
    cases = summary["cases"]
    timings = summary["timings_ms"]
    if (
        timings.keys() != required
        or not 40 <= len(cases) <= 60
        or not all(k.strip() for k in cases)
    ):
        raise ValueError("Missing engines or invalid adapter case inventory")
    for engine, times in timings.items():
        if list(times) != cases or any(
            type(t) not in (int, float) or t < 0 for t in times.values()
        ):
            raise ValueError(f"Incomplete {engine} adapter results")


def run_suite(name, command, report):
    # Capture the runner report even if the launcher is interrupted during cleanup.
    Path(".schemii").mkdir(exist_ok=True)
    with tempfile.TemporaryFile(dir=".schemii") as output:
        try:
            # Only the leased Artisan launcher receives the prepared instance handle.
            if name == "artisan" and not os.getenv("SCHEMII_ARTISAN_LANE"):
                raise ValueError(
                    "Missing Artisan lease. Run the prepare commands shown by ./ci.sh --plan"
                )
            if name == "drill":
                offline(command, stdout=output)
            else:
                run(command, stdout=output, pass_fds=(7,) if name == "artisan" else ())
        finally:
            output.seek(0)
            record_suite(name, output.readlines(), report)
    summary = report["suites"][name]
    validate_summary(name, summary)
    print(f"{name}: {summary['tests_run']} executed, cleanup {summary['cleanup']}")


def discover(base_ref, report):
    report["source"]["commit"] = git("rev-parse", "HEAD").strip()
    report["source"]["dirty"] = bool(git("status", "--porcelain", "-uall"))
    new = git_paths("ls-files", "--others", "--exclude-standard")
    files = sorted(
        p
        for p in git_paths("ls-files", "--cached") | new
        if p.suffix in SOURCE and not p.is_symlink() and p.is_file()
    )
    tests = [p for p in files if is_test(p)]
    report["test_files"] = len(tests)
    report["test_lines"] = sum(len(p.read_bytes().splitlines()) for p in tests)

    base = git("merge-base", "HEAD", base_ref).strip()
    report["source"]["base"] = base
    changed = new | git_paths("diff", "--name-only", "--no-renames", base, "--")
    selection = select_suites(changed, new, base)
    if report.get("mode") == "static":
        report["omitted_suites"] = list(selection)
        selection = {}
    paths = [p for p in files if p in changed]
    checks = [
        ("file sizes", partial(check_sizes, paths, base)),
        ("import boundaries", partial(check_imports, files)),
    ]
    python = [str(p) for p in paths if p.suffix == ".py"]
    executable = os.getenv("SCHEMII_CI_PYTHON") or (
        ".venv/bin/python" if os.access(".venv/bin/python", os.X_OK) else sys.executable
    )
    if python:
        script = (
            "import sys, pathlib\n"
            "for p in sys.argv[1:]: compile(pathlib.Path(p).read_bytes(), p, 'exec')"
        )
        checks.append(
            ("compile", partial(offline, [executable, "-B", "-c", script, *python]))
        )
    commands = [("git diff --check", ["git", "diff", "--check", base, "--"])]
    for path in paths:
        if path.suffix in {".js", ".mjs", ".cjs"}:
            commands.append(("node --check", ["node", "--check", "--", str(path)]))
        elif path.suffix == ".sh":
            commands.append(("bash -n", ["bash", "-n", "--", str(path)]))
    if any(p.startswith("src/") for p in python):
        commands.append(
            ("app import", [executable, "-B", "-c", "from schemii.main import app"])
        )
    checks.extend((label, partial(offline, cmd)) for label, cmd in commands)
    suites = {
        name: ["./start.sh", f"--test-{name}"] for name in selection if name != "drill"
    }
    if "drill" in selection:
        suites["drill"] = ["node", "--test", "--test-reporter=tap", DRILL_TEST]
    prepare = []
    if "adapters" in suites:
        prepare.append(["./start.sh", "--prepare-adapters"])
    if "artisan" in suites:
        prepare.append(["./start.sh", "--prepare-artisan", "--base", base_ref])
    # Consume the UI lease first, including teardown, even if static checks fail.
    checks[:0] = [
        (name, partial(run_suite, name, cmd, report)) for name, cmd in suites.items()
    ]
    plan = {
        "base": base,
        "mode": report.get("mode", "feedback"),
        "omitted_suites": report.get("omitted_suites", []),
        "selection": selection,
        "prepare": prepare,
        "compile": python,
        "commands": [*suites.values(), *(cmd for _, cmd in commands)],
        "common_imports": "src/schemii/common",
        "provider_imports": "checkout Python, stubs and shell Python heredocs",
        "file_limit": FILE_LIMIT,
        "test_files": report["test_files"],
        "test_lines": report["test_lines"],
    }
    return plan, checks


def elapsed(start):
    return round(1000 * (time.monotonic() - start))


@contextmanager
def timed(step):
    start = time.monotonic()
    step["status"] = "failed"
    try:
        yield
        step["status"] = "passed"
    finally:
        step["duration_ms"] = elapsed(start)


def save(report):
    root = Path(".schemii/local-ci")
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(dir=root, prefix="run-"))
    report["run_id"] = directory.name
    path = directory / "receipt.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(path)
    print(f"Receipt: {path}")


def timeout(signum, frame):
    raise TimeoutError("local check timed out after 55 seconds")


def interrupt(signum, frame):
    raise InterruptedError("Local checks interrupted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", default="origin/main", help="compare with this Git ref"
    )
    parser.add_argument(
        "--plan", action="store_true", help="show checks without running them"
    )
    parser.add_argument("--static", action="store_true", help="run static checks only")
    args = parser.parse_args()
    title = "Static checks" if args.static else "Local checks"
    os.environ.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    start = time.monotonic()
    steps: list[dict] = [{"command": ["discovery"]}]
    report: dict = {
        "schema": 1,
        "mode": "static" if args.static else "feedback",
        "acceptance": False,
        "source": {"commit": None, "dirty": True},
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "failed",
        "tests_run": 0,
        "suites": {},
        "test_lines": None,
        "test_files": None,
        "commands": steps,
    }
    signal.signal(signal.SIGALRM, timeout)
    signal.signal(signal.SIGTERM, interrupt)
    signal.alarm(55)
    try:
        with timed(steps[0]):
            plan, checks = discover(args.base, report)
        if args.plan:
            print(json.dumps(plan, indent=2))
            return 0
        if args.static:
            print("Static checks only. No test suites will run.", flush=True)
        report["selection"] = plan["selection"]
        steps.extend(
            {"command": [label], "status": "not_run", "duration_ms": 0}
            for label, _ in checks
        )
        if os.getenv("SCHEMII_ARTISAN_LANE") and "artisan" not in plan["selection"]:
            raise ValueError("Artisan selection changed since preparation")
        selected = plan["selection"] or plan["omitted_suites"]
        if selected:
            source = source_identity()
            if any(source[key] != report["source"][key] for key in ("commit", "dirty")):
                raise ValueError("Source changed during discovery")
            report["source"]["fingerprint"] = source["fingerprint"]
        for step, (label, check) in zip(steps[1:], checks):
            print("+", label, flush=True)
            with timed(step):
                check()
        if selected and source_identity() != source:
            raise ValueError("Source changed during checks")
        report["status"] = "passed"
    except Exception as error:
        report["failure"] = type(error).__name__
        if isinstance(error, subprocess.CalledProcessError):
            report["exit_code"] = error.returncode
        print(f"{title} failed: {error}", file=sys.stderr)
        return 124 if isinstance(error, TimeoutError) else 1
    finally:
        signal.alarm(0)
        if not args.plan:
            report["duration_ms"] = elapsed(start)
            save(report)
    print(
        f"{title} passed in {elapsed(start) / 1000:.1f}s, {report['tests_run']} tests executed"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
