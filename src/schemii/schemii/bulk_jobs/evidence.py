"""Bind one exact dispatch and its intended commit to private provider evidence."""

from dataclasses import asdict
import hashlib
import json

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.adapter import BulkEvidence, BulkOutcome


def unresolved():
    return ApiProblem(
        409,
        "bulk_outcome_unconfirmed",
        "The database could not confirm this batch. Check again later or archive without resuming.",
    )


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _present(value):
    return isinstance(value, str) and bool(value.strip())


def _dispatch(job, index, evidence):
    if not (
        isinstance(evidence, BulkEvidence)
        and _present(evidence.identity)
        and evidence.identity == job.get("physicalTarget")
        and _present(evidence.transaction_id)
        and _present(job.get("attempt"))
    ):
        raise unresolved()
    return _digest(
        [
            job["ownerId"],
            job["workspaceId"],
            job["id"],
            job["target"],
            job["workspaceRevision"],
            job["settingsRevision"],
            job["attempt"],
            index,
            job["batches"][index]["sql"],
            asdict(evidence),
        ]
    )


def checkpoint(job, index, evidence, *, committing):
    """Called under the job lock, with a revision CAS, before each send."""
    batch = job["batches"][index]
    previous = "running" if committing else "pending"
    if (
        job["status"] != "running"
        or batch["status"] != previous
        or any(b["status"] != "committed" for b in job["batches"][:index])
    ):
        raise unresolved()
    digest = _dispatch(job, index, evidence)
    if committing:
        if batch.get("proof") != dict(provider=asdict(evidence), dispatch=digest):
            raise unresolved()
        batch["proof"]["intent"] = _digest([digest, "committed", index + 1])
        batch["status"] = "committing"
    else:
        batch.pop("reconciledAt", None)
        batch.pop("reconciledOutcome", None)
        batch.update(
            status="running",
            errorMessage=None,
            proof=dict(provider=asdict(evidence), dispatch=digest),
        )


def pending(job):
    if job["status"] != "reconciliation_required":
        raise ApiProblem(
            409, "bulk_reconciliation_not_required", "This job has no uncertain batch."
        )
    try:
        index = next(
            i for i, b in enumerate(job["batches"]) if b["status"] != "committed"
        )
        batch = job["batches"][index]
        if batch["status"] != "uncertain" or any(
            b["status"] != "pending" for b in job["batches"][index + 1 :]
        ):
            raise unresolved()
        proof = batch["proof"]
        evidence = BulkEvidence(**proof["provider"])
        digest = _dispatch(job, index, evidence)
        if proof["dispatch"] != digest or (
            "intent" in proof
            and proof["intent"] != _digest([digest, "committed", index + 1])
        ):
            raise unresolved()
        return index, evidence
    except (KeyError, TypeError, StopIteration):
        raise unresolved() from None


def reconcile(job, outcome: BulkOutcome, timestamp):
    index, expected = pending(job)
    if not isinstance(outcome, BulkOutcome) or outcome.evidence != expected:
        raise unresolved()
    batch = job["batches"][index]
    if outcome.status == "committed" and "intent" in batch["proof"]:
        batch["status"] = "committed"
    elif outcome.status == "aborted":
        batch["status"] = "pending"
    else:
        raise unresolved()
    batch.update(
        reconciledAt=timestamp, reconciledOutcome=outcome.status, errorMessage=None
    )
    complete = all(b["status"] == "committed" for b in job["batches"])
    job.update(status="completed" if complete else "paused", errorMessage=None)


def archive_record(job):
    """Retain original private attempt evidence independently of job/workspace deletion."""
    return {
        **{
            k: job[k]
            for k in (
                "id",
                "workspaceId",
                "ownerId",
                "revision",
                "status",
                "target",
                "physicalTarget",
                "attempt",
                "permitGeneration",
                "workspaceRevision",
                "settingsRevision",
            )
            if k in job
        },
        "recordDigest": _digest(job),
        "batches": [
            {
                k: batch[k]
                for k in (
                    "status",
                    "proof",
                    "committedAt",
                    "reconciledAt",
                    "reconciledOutcome",
                )
                if k in batch
            }
            for batch in job["batches"]
        ],
    }
