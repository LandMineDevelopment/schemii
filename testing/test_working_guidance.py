"""Only fixed rebuild policy hints may accompany the existing denial."""

from unittest import TestCase

from schemii.common.backends.files import RebuildBlocker, WorkingError
from schemii.common.connections.file_http import working_problem


class WorkingGuidance(TestCase):
    def test_bounded_rebuild_denial(self):
        for reason in RebuildBlocker:
            error = WorkingError("working_denied", rebuild=reason)
            problem = working_problem(error)
            self.assertEqual(
                (problem.status_code, problem.code), (403, "working_denied")
            )
            self.assertEqual(problem.details, {"rebuild": reason.value})
            self.assertRegex(reason.value, r"^[a-z_]{1,32}$")
        untrusted = WorkingError("working_denied")
        setattr(untrusted, "rebuild", "private SQL")
        for error in (
            untrusted,
            WorkingError("working_denied"),
            WorkingError("working_backup_required", rebuild=RebuildBlocker.PLAIN),
        ):
            self.assertEqual(working_problem(error).details, {})
