"""Static checks over the current checkout. Never import files under inspection."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import re

TEST_LIMIT = 5000
FILE_LIMIT = 500
SOURCE = {
    ".py",
    ".pyi",
    ".js",
    ".mjs",
    ".cjs",
    ".jsx",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".sh",
    ".bash",
    ".sql",
    ".html",
    ".css",
}
PRODUCTS = {"schemii", "schemoo", "schemer", "ai"}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e", "unit"}
TEST_NAME = re.compile(r"(^|[-_.])(tests?|specs?|unit|conftest)([-_.]|$)")
TEST_SCRIPTS = ("test*.py", "dev/*_contract.py", "scripts/smoke-*.py")
INFRASTRUCTURE = {
    "test.sh",
    "testing/test.sh",
    "testing/launcher.sh",
    "testing/setup.sh",
    "testing/provision.py",
    "testing/agents/browser.py",
    "testing/agents/doctor.py",
    "testing/agents/guard.py",
    "scripts/ci/test_selection.py",
}


def is_test(path: Path) -> bool:
    name = path.as_posix()
    if name in INFRASTRUCTURE:
        return False
    return (
        any(path.match(pattern) for pattern in TEST_SCRIPTS)
        or bool(TEST_DIRS.intersection(path.parts[:-1]))
        or bool(TEST_NAME.search(path.stem))
        or (
            name.startswith("testing/")
            and not name.startswith(("testing/harness/", "testing/database/"))
        )
    )


def check_tests(lines: int) -> None:
    if lines >= TEST_LIMIT:
        raise ValueError(f"{lines} automated test lines, must be below {TEST_LIMIT}")
    print(f"{lines} automated test lines (limit <{TEST_LIMIT}), 0 tests executed")


def check_imports(files: list[Path]) -> None:
    for path in files:
        if not path.is_relative_to("src/schemii/common") or path.suffix not in {
            ".py",
            ".pyi",
        }:
            continue
        package = ".".join(path.parent.relative_to("src").parts)
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), package)
                targets = [f"{module}.{alias.name}" for alias in node.names]
            else:
                continue
            for target in targets:
                # The checkout root also exposes src.schemii as a namespace.
                normalized = target.removeprefix("src.")
                root, _, rest = normalized.partition(".")
                product = rest.partition(".")[0] if root == "schemii" else root
                if product in PRODUCTS or normalized == "schemii.*":
                    raise ValueError(
                        f"{path}:{node.lineno}: common cannot import {target}"
                    )
