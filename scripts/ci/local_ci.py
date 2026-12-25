"""Fast, offline checks for the files in this change. Manual QA uses ./test.sh."""

import argparse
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

from guardrails import (
    FILE_LIMIT,
    SOURCE,
    TEST_LIMIT,
    check_imports,
    check_tests,
    is_test,
)


def run(command, *, capture=False, env=None):
    # Kill the whole check, including children holding pipes open, on timeout.
    with subprocess.Popen(
        command,
        start_new_session=True,
        stdout=subprocess.PIPE if capture else None,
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


def offline(command):
    # Never load a deployment's database settings or credentials for a smoke check.
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCHEMII_")}
    env.update(
        PYTHONPATH=str(Path("src").resolve()),
        SCHEMII_DEPLOYMENT_MODE="local-development",
        SCHEMII_TARGET_EGRESS_MODE="internal-only",
        SCHEMII_ALLOWED_TARGET_HOSTS="localhost",
        SCHEMII_STORAGE_MODE="memory",
    )
    run(command, env=env)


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
    changed = new | git_paths("diff", "--name-only", "--diff-filter=ACMRT", base, "--")
    paths = [p for p in files if p in changed]
    checks = [
        ("test lines", partial(check_tests, report["test_lines"])),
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
    plan = {
        "base": base,
        "compile": python,
        "commands": [cmd for _, cmd in commands],
        "common_imports": "src/schemii/common",
        "provider_imports": "checkout Python, stubs and shell Python heredocs",
        "file_limit": FILE_LIMIT,
        "test_lines": report["test_lines"],
        "test_limit_exclusive": TEST_LIMIT,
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
    raise TimeoutError("offline check timed out after 55 seconds")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", default="origin/main", help="compare with this Git ref"
    )
    parser.add_argument(
        "--plan", action="store_true", help="show checks without running them"
    )
    args = parser.parse_args()
    os.environ.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    start = time.monotonic()
    steps: list[dict] = [{"command": ["discovery"]}]
    report = {
        "schema": 1,
        "mode": "feedback",
        "acceptance": False,
        "source": {"commit": None, "dirty": True},
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "failed",
        "tests_run": 0,
        "test_lines": None,
        "test_files": None,
        "commands": steps,
    }
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(55)
    try:
        with timed(steps[0]):
            plan, checks = discover(args.base, report)
        if args.plan:
            print(json.dumps(plan, indent=2))
            return 0
        steps.extend(
            {"command": [label], "status": "not_run", "duration_ms": 0}
            for label, _ in checks
        )
        for step, (label, check) in zip(steps[1:], checks):
            print("+", label, flush=True)
            with timed(step):
                check()
        report["status"] = "passed"
    except Exception as error:
        print(f"Offline checks failed: {error}", file=sys.stderr)
        return 124 if isinstance(error, TimeoutError) else 1
    finally:
        signal.alarm(0)
        if not args.plan:
            report["duration_ms"] = elapsed(start)
            save(report)
    print(f"Offline checks passed in {elapsed(start) / 1000:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
