"""Short-lived receipt identities. All calls run under the owner's admission lock."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib

from schemii.common.api.errors import ApiProblem

WINDOW = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class Submission:
    owner: str
    workspace: str
    key: str

    @property
    def expires_at(self) -> datetime:
        return datetime.fromtimestamp(int(self.key[:13]) / 1000, timezone.utc) + WINDOW

    def check_time(self, now: datetime) -> None:
        if self.expires_at <= now:
            raise ApiProblem(
                410,
                "bulk_submission_expired",
                "Submission expired. Check saved jobs before reviewing another write.",
            )
        if self.expires_at - WINDOW > now + timedelta(minutes=2):
            raise ApiProblem(
                422,
                "bulk_submission_clock",
                "Check the device clock before submitting this job.",
            )


def fingerprint(body, job_id):
    """Bind the endpoint and normalized review, including every batch or resume revision."""
    action = "create" if job_id is None else "resume:" + job_id
    return hashlib.sha256((action + "\n" + body.model_dump_json()).encode()).digest()


class SubmissionStore:
    def __init__(self):
        self.memory = {}

    def lookup(self, cursor, submission):
        if cursor is not None:
            # Read expiry and the receipt in one database snapshot. A different
            # owner's expiry cleanup must never make an old key look new.
            cursor.execute(
                """SELECT clock_timestamp() AS observed, workspace_id, request_digest, job_id
                   FROM (SELECT 1) AS observation
                   LEFT JOIN schemii.bulk_submissions
                     ON owner_id=%s AND submission_key=%s""",
                (submission.owner, submission.key),
            )
            row = cursor.fetchone()
            submission.check_time(row["observed"])
            if row["workspace_id"] is None:
                return None
        else:
            now = datetime.now(timezone.utc)
            submission.check_time(now)
            for key, entry in list(self.memory.items()):
                if entry["expires_at"] <= now:
                    del self.memory[key]
            row = self.memory.get((submission.owner, submission.key))
        if row and row["workspace_id"] != submission.workspace:
            raise ApiProblem(
                409, "bulk_submission_changed", "This key belongs to another review."
            )
        return row

    def save(self, cursor, submission, job_id=None, digest=None):
        if cursor is None:
            self.memory[submission.owner, submission.key] = dict(
                workspace_id=submission.workspace,
                request_digest=digest,
                job_id=job_id,
                expires_at=submission.expires_at,
            )
            return
        cursor.execute(
            """INSERT INTO schemii.bulk_submissions
               (owner_id, submission_key, workspace_id, request_digest, job_id, expires_at)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (
                submission.owner,
                submission.key,
                submission.workspace,
                digest,
                job_id,
                submission.expires_at,
            ),
        )
        cursor.execute(
            """DELETE FROM schemii.bulk_submissions WHERE (owner_id, submission_key) IN (
                   SELECT owner_id, submission_key FROM schemii.bulk_submissions
                   WHERE expires_at <= statement_timestamp()
                   ORDER BY expires_at LIMIT 32 FOR UPDATE SKIP LOCKED)"""
        )
