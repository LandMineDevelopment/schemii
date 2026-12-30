# Evidence for release and product decisions

Use [the offline checker](../testing/workflow_evidence.py) for two separate
questions. The release checklist asks whether the required observations are
present on the selected build. The study asks how often an enrolled participant
finishes a fixed task. Neither command starts a server, reads another application,
collects telemetry, changes a release or makes a network request.

Run from the repository root with Python 3.10 or newer. Store private JSON
under the ignored `.schemii/` directory with mode 0600. Do not submit inputs,
exports, credentials, prompts, screenshots, account IDs or free text.

## One candidate, six cases

For a release exercise, obtain the full 40-character candidate commit from
the release owner **before** inspecting the evidence. Start from a clean,
dedicated checkout. Keep the pin independent of any submitted result.

```bash
umask 077
mkdir -p .schemii
evidence=$(mktemp -d -p .schemii workflows-XXXXXXXX)
python3 testing/workflow_evidence.py cases
python3 testing/workflow_evidence.py template "$candidate" > "$evidence/release.json"
python3 testing/workflow_evidence.py release "$candidate" "$evidence/release.json"
```

The blank checklist exits 1 and reports all six gaps. The template has one row per case. Keep each
unsuccessful attempt as a separate file and retain its original logs. Never
overwrite a failure with an unrelated pass.

### Execute the cases

Use the [fixture setup](../testing/README.md) and [isolated QA
runbook](../testing/harness/README.md). This is a separate, operator-authorized
release exercise. Keep everyday PR feedback separate. Run the disposable
adapter exercises **before** the browser lease. Verify the source for every
step. Stop if the deployed commit or a dirty source cannot be reconciled.

1. On that build follow [adapter preparation and cleanup](testing-feedback.md).
   Retain the original exit status, suite timings, assertions and separate
   cleanup records for `./start.sh --test-adapters --ddl` and
   `./start.sh --test-adapters --recovery`. Never fault-inject on user data.
2. Allocate isolated test-owned fixtures. For every task declare the exact
   resource IDs, effective-access checks, permitted writes, expected values
   and cleanup ownership in the private lane manifest. Use its `lifecycle`
   scenarios with the case IDs below. Limit the product and viewport for each
   assignment. An unavailable engine or missing grant is a blocked step.
3. Use `./test.sh plan` and `doctor` as documented. Prepare each assignment with
   `./test.sh prepare --controller t3 --fixtures FILE --tracks lifecycle --products PRODUCT --viewports VIEWPORT`
   and the documented account and run options. Replace the placeholders with
   the reviewed manifest, one product and one viewport for this task. The
   default harness track skips the lifecycle resource and access checks.
   Continue with `status`, `run` and `claim`. Register only prepared accounts.
   Dispatch to the reported ready lanes. Each worker uses only its session file,
   `begin`, harness `action`, image `inspect` and `checkpoint`. Retain actual
   data checks separately from inspected visual results. A download alone
   does not establish content. Use `inspect-download` against expected data.
4. Arrange independent review in another owned lane or after the first worker
   releases the lane. Use `finish`, `report`, `stop` and `cleanup`. Retire
   only the fixtures created for this run and confirm every owned grant,
   temporary object and session is accounted for. Preserve the private report.

| Case | Reproducible exercise and expected result |
|---|---|
| `migration` | Review the selected PostgreSQL namespace and dependency order in a disposable design. Compare with the [round-trip fixture](../testing/ddl_roundtrip.py). Its rejected migration leaves item 7 and the other schema intact. The approved change commits every step, and a second plan is empty. |
| `recovery` | Inspect the [disposable working-copy exercise](../testing/working_claims.py) through interruption, restart and upgrade. A committed edit stays committed, an uncertain receipt stays uncertain, the alias remains blocked, and the upgrade grants no new rights. |
| `measure-postgresql`, `measure-sqlite`, `measure-duckdb` | Use equivalent disposable sales rows `(id, region, units)` of `(1, East, 3)`, `(2, East, 4)`, `(3, West, 11)` for each engine. Save Sum of units on fact key id, reopen the pinned measure in Schemer and filter to East. Expect 7. Drill and inspect the contributor CSV for exactly the first two id/unit pairs, without West or duplicates. Do not substitute a different engine. |
| `portable` | Export one saved design containing `items(id, label)` with primary key id. Review the file then cancel, checking the source is unchanged. Review again, confirm a new detached workspace, close and reopen it. Verify revision 1, both columns and the original primary key without binding a live target. |

For each case fill in the **observed** revision and booleans `clean` and
`isolated`. Set each step and `cleanup` to `passed`, `failed`, `blocked`,
`skipped` or `missing`. Keep the expected and actual data, test and source
fingerprints, evidence paths and independent verdict in a private record.
Record its lowercase SHA-256 as `evidence_sha256`. Use different random
16-digit lowercase hex aliases for `tester` and `reviewer`. Set `review` to
`pending`, `approved` or `rejected`. Inspect originals independently before
marking any case approved.

Rerun `release` with the same pin. Exit 0 means complete operator attestations
for all six cases. It cannot authenticate aliases, verify the supplied digest
against private files or certify the running system. Exit 1 lists gaps and
exit 2 rejects invalid input. Keep UI failures and unverified teardown visible
even if narrower checks succeeded.

## Opt-in outcome comparison

Plan the same task, recruitment criteria, observation window and support
definition for both releases in advance. Use separate files for a moderated
`usability` study and for explicitly opted-in `production` observations. Use
the case IDs and checkpoint order from `cases`. Record one first attempt per
participant, task, build and viewport. Record only aggregate counts. Choose a
random 16-digit lowercase hex code per matched cohort. Keep participants and
consent records outside the file. Never mix trial and production observations.

The following synthetic file shows a matched comparison. Save it privately as
`study.json` and run `python3 testing/workflow_evidence.py study study.json`.

```json
{
  "protocol": "schemii-workflows-v1",
  "scope": "usability",
  "opt_in": true,
  "window_days": 7,
  "baseline": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "candidate": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "rows": [
    {
      "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "case": "portable", "cohort": "0123456789abcdef", "viewport": "desktop",
      "enrolled": 11, "attempts": 10, "completed": 7, "missing_outcome": 1,
      "dropoffs": {"export": 0, "review": 2, "reopen": 0},
      "needed_support": 2, "missing_support": 2
    },
    {
      "revision": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "case": "portable", "cohort": "0123456789abcdef", "viewport": "desktop",
      "enrolled": 11, "attempts": 10, "completed": 8, "missing_outcome": 0,
      "dropoffs": {"export": 0, "review": 2, "reopen": 0},
      "needed_support": 1, "missing_support": 0
    }
  ]
}
```

Report nonstarters separately. Every attempt must be completed, dropped at
one checkpoint or missing an outcome. Count each attempt requiring assistance
once, even if multiple contacts occurred. The support rate excludes missing
support responses. Use the raw counts to assess the denominator.

Here the recorded completion rate rises from 70% to 80%. If the baseline's
missing response was a success, there is no improvement. The range is 0 to
10 percentage points. Both arms lost two attempts at review, suggesting a
specific place to investigate. This range addresses missing outcomes only.
Sampling error, recruitment bias, task mix and learning effects remain.
No causal recommendation follows from a small or unrepresentative sample.

Each comparison holds case, cohort and viewport fixed. Unpaired rows and zero
attempts remain visible with exit 1 and no delta. Do not average percentages
across cohorts. Insufficient responses may still yield a structurally valid
file. Exit 0 means all rows were paired, without any claim of statistical power.

Run the synthetic regression checks with
`python3 -B -m unittest testing.test_workflow_evidence`. They exercise the
checker without claiming application acceptance or sampling any users.
