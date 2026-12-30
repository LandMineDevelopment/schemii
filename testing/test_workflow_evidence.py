"""Synthetic decision tests. No device, application or study data required."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from testing import workflow_evidence as evidence

BASE = "a" * 40
HEAD = "b" * 40


def checklist():
    data = evidence.template(HEAD)
    for i, case in enumerate(data["cases"]):
        case.update(
            revision=HEAD,
            isolated=True,
            clean=True,
            tester="1" * 16,
            reviewer="2" * 16,
            review="approved",
            evidence_sha256=f"{i:064x}",
            cleanup="passed",
            steps=dict.fromkeys(case["steps"], "passed"),
        )
    return data


def cohort(revision):
    return dict(
        revision=revision, cohort="1" * 16, viewport="desktop", case="portable",
        enrolled=11, attempts=10, completed=7, missing_outcome=1,
        dropoffs={"export": 0, "review": 2, "reopen": 0},
        needed_support=2, missing_support=2,
    )


def study():
    return dict(
        protocol=evidence.PROTOCOL, scope="usability", opt_in=True, window_days=7,
        baseline=BASE, candidate=HEAD, rows=[cohort(BASE), cohort(HEAD)],
    )


class ReleaseChecks(unittest.TestCase):
    def test_only_complete_evidence_survives(self):
        result = evidence.release(checklist(), HEAD)
        self.assertEqual(result["complete"], 6)
        self.assertEqual(result["status"], "evidence_complete")
        self.assertNotIn("tester", json.dumps(result))
        template = evidence.template(HEAD)
        self.assertEqual(evidence.release(template, HEAD)["complete"], 0)

    def test_checks_cannot_hide_failure_or_omission(self):
        plan = checklist()
        cases = {c["case"]: c for c in plan["cases"]}
        cases["portable"]["steps"]["export"] = "failed"
        cases["migration"]["steps"]["rollback"] = "skipped"
        cases["recovery"]["cleanup"] = "blocked"
        cases["measure-postgresql"]["review"] = "rejected"
        cases["measure-sqlite"]["revision"] = BASE
        del cases["measure-duckdb"]
        plan["cases"] = list(cases.values())
        result = evidence.release(plan, HEAD)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["complete"], 0)
        self.assertEqual(result["gaps"]["measure-duckdb"], {"case": "missing"})
        self.assertEqual(result["gaps"]["measure-sqlite"], {"revision": "mismatch"})
        self.assertEqual(result["gaps"]["recovery"], {"cleanup": "blocked"})
        self.assertEqual(result["gaps"]["migration"], {"rollback": "skipped"})
        self.assertEqual(result["gaps"]["portable"], {"export": "failed"})

    def test_requires_isolation_clean_source_independent_review_and_evidence(self):
        for patch in (dict(isolated=False), dict(clean=None), dict(reviewer="1" * 16),
                      dict(tester=None), dict(review="pending"), dict(evidence_sha256=None)):
            with self.subTest(patch=patch):
                plan = checklist()
                plan["cases"][0].update(patch)
                self.assertEqual(evidence.release(plan, HEAD)["complete"], 5)

    def test_invalid_records(self):
        with self.assertRaises(ValueError):
            evidence.release(checklist(), BASE)
        for edit in (
            lambda rows: rows.append(rows[0]),
            lambda rows: rows[0].update(steps={"start": "passed"}),
            lambda rows: rows[0].update(clean=1),
            lambda rows: rows[0].update(comment="private"),
            lambda rows: rows[0].update(revision=HEAD[:12]),
        ):
            data = checklist()
            edit(data["cases"])
            with self.assertRaises(ValueError):
                evidence.release(data, HEAD)


class StudyChecks(unittest.TestCase):
    def test_paired_completion_missingness_and_support(self):
        data = study()
        data["rows"][1].update(completed=8, missing_outcome=0)
        result = evidence.study(data)
        self.assertEqual(result["matched"], 1)
        comparison, = result["comparisons"]
        self.assertEqual(comparison["baseline"]["not_started"], 1)
        self.assertEqual(comparison["baseline"]["support_pct_of_observed"], 25)
        self.assertEqual(comparison["candidate"]["dropoffs"]["review"], 2)
        self.assertEqual(comparison["recorded_delta_pp"], 10)
        self.assertEqual(comparison["missing_outcome_range_pp"], [0, 10])

    def test_different_viewports_cohorts_and_cases_are_excluded(self):
        for patch in (dict(viewport="mobile"), dict(cohort="f" * 16),
                      dict(case="migration", dropoffs=dict(review=2, rollback=0, apply=0))):
            data = study()
            data["rows"][0].update(patch)
            result = evidence.study(data)
            self.assertEqual(result["matched"], 0)
            self.assertEqual(result["unmatched"], 2)
            self.assertNotIn("recorded_delta_pp", result["comparisons"][0])

    def test_no_denominator_is_unknown(self):
        data = study()
        data["rows"][0].update(attempts=0, completed=0, missing_outcome=0,
                               needed_support=0, missing_support=0,
                               dropoffs=dict(export=0, review=0, reopen=0))
        c, = evidence.study(data)["comparisons"]
        self.assertEqual(c["gap"], "no_attempts")
        self.assertIsNone(c["baseline"]["completion_pct"])
        self.assertIsNone(c["baseline"]["support_pct_of_observed"])

    def test_refuses_unconsented_extra_private_data_and_impossible_counts(self):
        for patch in (dict(opt_in=False), dict(baseline=HEAD), dict(rows=[]), dict(scope="both"),
                      dict(rows=[cohort(BASE), cohort(BASE)])):
            with self.assertRaises(ValueError):
                evidence.study({**study(), **patch})
        for patch in (dict(completed=True), dict(missing_support=-1), dict(needed_support=10),
                      dict(comment="private"), dict(attempts=11), dict(revision="f" * 40),
                      dict(cohort="name"), dict(dropoffs={"export": 2})):
            data = study()
            data["rows"][0].update(patch)
            with self.assertRaises(ValueError):
                evidence.study(data)


class OfflineCLI(unittest.TestCase):
    def test_incomplete_json_and_private_input_handling(self):
        with tempfile.TemporaryDirectory() as private:
            path = Path(private) / "evidence.json"

            def run(*arguments):
                return subprocess.run([sys.executable, "-B", evidence.__file__, *arguments],
                                      capture_output=True, text=True)

            path.write_text(run("template", HEAD).stdout)
            result = run("release", HEAD, path)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["complete"], 0)
            path.write_text(json.dumps(study()))
            self.assertEqual(run("study", path).returncode, 0)
            path.write_text('{"private":0,"private":1}')
            result = run("study", path)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("private", result.stderr)
            self.assertIn("Duplicate", result.stderr)


if __name__ == "__main__":
    unittest.main()
