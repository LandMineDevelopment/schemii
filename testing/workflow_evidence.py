"""Score private, operator-supplied workflow evidence without contacting an app."""

import argparse
import json
import re
import sys
from pathlib import Path

PROTOCOL = "schemii-workflows-v1"
CASES = {
    "migration": {
        "review": "Review the intended PostgreSQL schema, dependencies and rollback.",
        "rollback": "A rejected apply retains item 7 and leaves the decoy schema intact.",
        "apply": "All reviewed steps commit. The next plan is empty and decoys are unchanged.",
    },
    "recovery": {
        "interrupt": "Interrupt the disposable working copy after a save and a lost receipt.",
        "restart": "Committed and uncertain receipts stay distinct. The alias cannot write.",
        "upgrade": "The recovered copy preserves evidence and grants no new access.",
    },
    "portable": {
        "export": "Export a saved design with items(id, label) and its primary key.",
        "review": "Review exactly one table and cancel. The original workspace is unchanged.",
        "reopen": "Import as a new detached workspace and reopen revision 1 with both columns.",
    },
}
for engine in ("postgresql", "sqlite", "duckdb"):
    CASES[f"measure-{engine}"] = {
        "save": "Save Sum of units on fact key id. Reopen the pinned measure in Schemer.",
        "display": "For East with ids 1 and 2, show 7 units. West's 11 units are excluded.",
        "drill": "Only ids 1 and 2 contribute, with units 3 and 4 respectively.",
        "export": "Contributor CSV contains exactly both matching id and units pairs.",
    }


class InvalidEvidence(ValueError):
    """A diagnostic that does not include the private input."""


def require(ok, message):
    if not ok:
        raise InvalidEvidence(message)


def fields(obj, names):
    require(isinstance(obj, dict) and set(obj) == set(names), "Missing or unexpected fields")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate JSON field")
    return result


def is_hex(value, size):
    return isinstance(value, str) and len(value) == size and bool(re.fullmatch("[0-9a-f]+", value))


def pin(value):
    require(is_hex(value, 40), "Provide the full lowercase Git commit")
    return value


def template(candidate):
    return {
        "protocol": PROTOCOL,
        "candidate": pin(candidate),
        "cases": [{
            "case": case,
            "revision": None,
            "clean": None,
            "isolated": None,
            "steps": {step: "missing" for step in expected},
            "cleanup": "missing",
            "tester": None,
            "reviewer": None,
            "review": "pending",
            "evidence_sha256": None,
        } for case, expected in CASES.items()],
    }


def inspect_case(row, candidate):
    fields(row, ("case", "revision", "clean", "isolated", "steps", "cleanup", "tester", "reviewer",
                 "review", "evidence_sha256"))
    name = row["case"]
    require(isinstance(name, str) and name in CASES, "Unknown workflow")
    require(row["revision"] is None or is_hex(row["revision"], 40), "Invalid tested revision")
    require(row["review"] in ("pending", "rejected", "approved"), "Invalid review status")
    for key, size in (("tester", 16), ("reviewer", 16), ("evidence_sha256", 64)):
        require(row[key] is None or is_hex(row[key], size), f"Expected {size} hex digits for {key}")
    fields(row["steps"], CASES[name])
    gaps = {}
    for key in ("clean", "isolated"):
        require(type(row[key]) is bool or row[key] is None, "Invalid build or isolation flag")
        if row[key] is not True:
            gaps[key] = "unconfirmed"
    if row["revision"] != candidate:
        gaps["revision"] = "missing" if row["revision"] is None else "mismatch"
    for step, status in {**row["steps"], "cleanup": row["cleanup"]}.items():
        require(status in ("passed", "failed", "blocked", "skipped", "missing"), "Invalid step status")
        if status != "passed":
            gaps[step] = status
    if not row["evidence_sha256"]:
        gaps["evidence"] = "missing"
    if not row["tester"] or not row["reviewer"] or row["tester"] == row["reviewer"]:
        gaps["independent_review"] = "unconfirmed"
    if row["review"] != "approved":
        gaps["review"] = row["review"]
    return name, gaps


def release(plan, candidate):
    fields(plan, ("protocol", "candidate", "cases"))
    require(plan["protocol"] == PROTOCOL, "Unknown workflow protocol")
    require(pin(plan["candidate"]) == pin(candidate), "Manifest does not match the requested candidate")
    require(isinstance(plan["cases"], list), "Expected a list of cases")
    results = {}
    for row in plan["cases"]:
        name, gaps = inspect_case(row, candidate)
        require(name not in results, "Duplicate workflow")
        results[name] = gaps
    unresolved = {name: results.get(name, {"case": "missing"}) for name in CASES
                  if name not in results or results[name]}
    return {
        "candidate": candidate,
        "required": len(CASES),
        "complete": len(CASES) - len(unresolved),
        "gaps": unresolved,
        "status": "incomplete" if unresolved else "evidence_complete",
        "scope": "Operator attestations only. Inspect original records before deciding on release.",
    }


def counts(row):
    """Account for an entire enrolled cohort, including people who never started."""
    fields(row, ("revision", "case", "cohort", "viewport", "enrolled", "attempts", "completed",
                 "dropoffs", "missing_outcome", "needed_support", "missing_support"))
    name = row["case"]
    require(isinstance(name, str) and name in CASES, "Unknown workflow")
    require(is_hex(row["cohort"], 16), "Use an anonymous cohort code")
    require(row["viewport"] in ("desktop", "mobile"), "Unknown viewport")
    fields(row["dropoffs"], CASES[name])
    values = [row[k] for k in ("enrolled", "attempts", "completed", "missing_outcome",
                               "needed_support", "missing_support")]
    require(all(type(v) is int and 0 <= v <= 1_000_000_000
                for v in [*values, *row["dropoffs"].values()]), "Expected bounded integer counts")
    enrolled, n, completed, missing, support, unknown = values
    require(0 < enrolled and n <= enrolled, "Invalid enrollment or attempts")
    require(completed + missing + sum(row["dropoffs"].values()) == n,
            "Account for each attempt exactly once")
    require(support + unknown <= n, "Support counts exceed attempts")
    return name, row["cohort"], row["viewport"]


def rate(numerator, denominator):
    return round(100 * numerator / denominator, 2) if denominator else None


def summary(row):
    n = row["attempts"]
    return {
        "enrolled": row["enrolled"],
        "not_started": row["enrolled"] - n,
        "attempts": n,
        "completed": row["completed"],
        "completion_pct": rate(row["completed"], n),
        "missing_outcome": row["missing_outcome"],
        "dropoffs": row["dropoffs"],
        "needed_support": row["needed_support"],
        "missing_support": row["missing_support"],
        "support_pct_of_observed": rate(row["needed_support"], n - row["missing_support"]),
    }


def comparison(pair):
    detail = {arm: summary(row) for arm, row in pair.items()}
    if len(pair) != 2:
        return {**detail, "gap": "missing_arm"}
    if any(not row["attempts"] for row in pair.values()):
        return {**detail, "gap": "no_attempts"}

    def bounds(row):
        n = row["attempts"]
        return row["completed"] / n, (row["completed"] + row["missing_outcome"]) / n

    low, high = bounds(pair["baseline"])
    after_low, after_high = bounds(pair["candidate"])
    return {
        **detail,
        "recorded_delta_pp": round(100 * (after_low - low), 2),
        "missing_outcome_range_pp": [
            round(100 * (after_low - high), 2),
            round(100 * (after_high - low), 2),
        ],
    }


def study(plan):
    fields(plan, ("protocol", "scope", "opt_in", "baseline", "candidate", "window_days", "rows"))
    require(plan["protocol"] == PROTOCOL, "Unknown workflow protocol")
    require(plan["scope"] in ("usability", "production"), "Use a single observation scope")
    require(plan["opt_in"] is True, "Only opted-in observations may be supplied")
    days = plan["window_days"]
    require(type(days) is int and 1 <= days <= 366, "Invalid observation window")
    revisions = {pin(plan[key]): key for key in ("baseline", "candidate")}
    require(len(revisions) == 2, "Choose distinct builds")
    require(isinstance(plan["rows"], list) and 0 < len(plan["rows"]) <= 500,
            "Supply 1 to 500 aggregate rows")
    pairs = {}
    for row in plan["rows"]:
        key = counts(row)
        arm = revisions.get(pin(row["revision"]))
        require(arm, "Unexpected build in study")
        pair = pairs.setdefault(key, {})
        require(arm not in pair, "Duplicate cohort, viewport, case and build")
        pair[arm] = row
    comparisons = [
        {"case": case, "cohort": cohort, "viewport": viewport, **comparison(pair)}
        for (case, cohort, viewport), pair in sorted(pairs.items())
    ]
    matched = sum("gap" not in item for item in comparisons)
    return {
        "scope": plan["scope"],
        "baseline": plan["baseline"],
        "candidate": plan["candidate"],
        "window_days": days,
        "matched": matched,
        "unmatched": len(comparisons) - matched,
        "comparisons": comparisons,
        "limits": "Descriptive only. Ranges vary missing outcomes, excluding sampling error and confounding.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    commands.add_parser("cases", help="Display the fixed checkpoints and expected data")
    commands.add_parser("template", help="Make a blank release checklist").add_argument("candidate")
    check = commands.add_parser("release", help="Audit a release checklist against an independent pin")
    check.add_argument("candidate")
    check.add_argument("file", type=Path)
    commands.add_parser("study", help="Compare opted-in cohorts").add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "cases":
            result = CASES
        elif args.command == "template":
            result = template(args.candidate)
        else:
            require(args.file.is_file(), "Expected a local file")
            with args.file.open("rb") as stream:
                raw = stream.read(1_000_001)
            require(len(raw) <= 1_000_000, "Use at most 1 MB of JSON")
            data = json.loads(raw, object_pairs_hook=unique)
            result = release(data, args.candidate) if args.command == "release" else study(data)
    except InvalidEvidence as error:
        parser.error(str(error))
    except (OSError, RecursionError, ValueError):
        parser.error("Invalid private input. Check fields, pins and counts against docs/workflow-evidence.md")
    print(json.dumps(result, indent=2))
    return int(result.get("status") == "incomplete" or bool(result.get("unmatched")))


if __name__ == "__main__":
    sys.exit(main())
