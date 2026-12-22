"""Fast, offline checks for the files in this change. Manual QA uses ./test.sh."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def git(*args: str) -> str:
    return os.fsdecode(subprocess.check_output(["git", *args]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", default="origin/main", help="compare with this Git ref"
    )
    parser.add_argument(
        "--plan", action="store_true", help="show checks without running them"
    )
    args = parser.parse_args()
    start = time.monotonic()
    base = git("merge-base", "HEAD", args.base).strip()
    changed = git("diff", "--name-only", "--diff-filter=ACMR", "-z", base, "--")
    new = git("ls-files", "--others", "--exclude-standard", "-z")
    paths = sorted(
        Path(name)
        for name in set((changed + new).split("\0"))
        if name and not Path(name).is_symlink() and Path(name).is_file()
    )
    python = [str(p) for p in paths if p.suffix == ".py"]
    commands = [["git", "diff", "--check", base, "--"]]
    for path in paths:
        if path.suffix in {".js", ".mjs", ".cjs"}:
            commands.append(["node", "--check", "--", str(path)])
        elif path.suffix == ".sh":
            commands.append(["bash", "-n", "--", str(path)])
    if any(p.parts[0] == "src" and p.suffix == ".py" for p in paths):
        commands.append([sys.executable, "-c", "from schemii.main import app"])
    if args.plan:
        print(
            json.dumps(
                {"base": base, "compile": python, "commands": commands}, indent=2
            )
        )
        return

    for name in python:
        compile(Path(name).read_bytes(), name, "exec")
    if python:
        print(f"Compiled {len(python)} changed Python files", flush=True)
    # Never load a deployment's database settings or credentials for a smoke check.
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCHEMII_")}
    env.update(
        PYTHONPATH=str(Path("src").resolve()),
        SCHEMII_DEPLOYMENT_MODE="local-development",
        SCHEMII_TARGET_EGRESS_MODE="internal-only",
        SCHEMII_ALLOWED_TARGET_HOSTS="localhost",
        SCHEMII_STORAGE_MODE="memory",
    )
    for command in commands:
        print("+", *command, flush=True)
        result = subprocess.run(command, env=env)
        if result.returncode:
            raise SystemExit(result.returncode)
    print(f"Offline checks passed in {time.monotonic() - start:.1f}s")


if __name__ == "__main__":
    main()
