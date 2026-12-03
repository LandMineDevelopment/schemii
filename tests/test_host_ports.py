"""Track deliberate numeric port literals without treating every number as a port."""

from collections import Counter
import json
from pathlib import Path
import re
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "tests/host-port-allowlist.json"
# Literal URL authorities, loopback addresses, the canonical port, and common
# listener/CLI/environment/Compose syntaxes. Computed ports are not inferred.
PORT_LITERAL = re.compile(
    r'(?i)https?(?:\+insecure)?://[^\s/"\'\x60<>{},]+:\d{2,5}(?![\d.])'
    r'|(?<![\w.])(?:localhost|\d{1,3}(?:\.\d{1,3}){3}|\[::1\]):\d{2,5}(?![\d.])'
    r'|\b8001\b'
    r'|(?:\b(?:listen|EXPOSE)\s+|--(?:port|publish)[ =]+|\b(?:[A-Z_]*PORT|published)\s*[=:]\s*["\']?)\d{2,5}(?![\d.])\b'
    r'|^\s*-\s*["\']?\d{2,5}:\d{2,5}(?=[/\s"\']|$)'
)
EXCLUDED = {
    "archive/": "Retired runtime and preserved examples",
    "testing/benchmarks/evidence/": "Historical benchmark results",
    "docs/plans/": "Historical design and acceptance plans",
}


def literal_locations():
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    for path in sorted(set(files.decode().split("\0")) - {""}):
        if path == INVENTORY.relative_to(ROOT).as_posix() or path.startswith(tuple(EXCLUDED)):
            continue
        source = ROOT / path
        if source.is_symlink() or not source.is_file():
            continue
        try:
            lines = source.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        for line_number, line in enumerate(lines, 1):
            for match in PORT_LITERAL.finditer(line):
                yield path, line_number, match.group().strip()


def test_no_new_hard_coded_host_ports():
    allowed = Counter()
    for group in json.loads(INVENTORY.read_text(encoding="utf-8")).values():
        for path, literals in group.items():
            for literal, count in literals.items():
                allowed[path, literal] = count
    found = Counter()
    violations = []
    for path, line, literal in literal_locations():
        found[path, literal] += 1
        if found[path, literal] > allowed[path, literal]:
            violations.append(f"{path}:{line}: {literal}")
    assert not violations, (
        "Use the launcher-selected SCHEMII_TEST_APP_PORT and derive the origin. "
        "Document deliberate canonical, internal, or fixture exceptions in host-port-allowlist.json.\n"
        + "\n".join(violations)
    )
    assert not (allowed - found), f"Prune unused port exceptions: {allowed - found}"


@pytest.mark.parametrize("line", [
    'origin = "https://localhost:9157"',
    'origin = "https://some-host.invalid:9157"',
    'listen 9157 ssl;',
    'SCHEMII_TEST_APP_PORT=9157',
    '  - "9157:8443"',
    'tool --port 9157',
    'tool --publish 9157:8443',
    'listen 192.168.1.2:9157 ssl;',
    'published: "9157"',
    'const HOST_PORT = 9157;',
])
def test_guard_recognizes_common_literal_port_forms(line):
    assert PORT_LITERAL.search(line)
