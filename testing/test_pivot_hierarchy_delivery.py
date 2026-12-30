"""A subtotal is a separately authorized grain, including on later pages."""

from types import SimpleNamespace
from unittest import TestCase

from schemii.common.api.errors import ApiProblem
from schemii.schemer.pivot import NESTED_PIVOT_COLUMNS, PIVOT_COLUMNS
from schemii.schemer.pivot_delivery import PivotResult
from testing.test_pivot_delivery import OPTIONS
from testing.test_pivot_groups import BOTH


def page(*rows, more=False, labels=NESTED_PIVOT_COLUMNS):
    return SimpleNamespace(
        rows=rows,
        next_cursor="next" if more else None,
        truncated=False,
        columns=[SimpleNamespace(name=key) for key in labels],
    )


class NestedDeliveryTest(TestCase):
    def test_group_totals_are_consistent_through_pages(self):
        # Same NULL parent, distinct NULL and empty children, one column.
        first = (
            [None, "A", 2, 2, 5, 5, 2, 1, 1, 1, 0, 0, 0, 0, 0, 0, 2]
            + [None, 1, 5, 2, 5, 5, 5]
            + [1, 0, 0, 0, 0, 0, 0]
        )
        last = first.copy()
        last[2] = last[3] = last[20] = 3
        last[17], last[24] = "", 0

        def after_first():
            result = PivotResult(dict(OPTIONS, **BOTH), export=False)
            result.validate(page(first, more=True), 2)
            return result

        after_first().validate(page(last), 2)
        for changed in (first, last[:17]):
            with self.assertRaises(ApiProblem):
                after_first().validate(page(changed), 2)
        for index in (19, 21, 22, 23, 24):
            changed = last.copy()
            changed[index] = 1
            with self.subTest(index=index), self.assertRaises(ApiProblem):
                after_first().validate(page(changed), 2)
        with self.assertRaises(ApiProblem):
            after_first().validate(page(last, labels=PIVOT_COLUMNS), 2)
        with self.assertRaises(ApiProblem):
            PivotResult(OPTIONS, export=False).validate(page(first), 1)

    def test_disabled_grains_and_absent_axis_are_not_null_members(self):
        options = dict(OPTIONS, rowLevels=2, rowSubtotals=False)
        row = (
            [r"\N", "A", 2, 2, 2, 2, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 1]
            + [r"\N"] * 7
            + [1, 0, 0, 0, 0, 0, 0]
        )
        original = row.copy()
        PivotResult(options, export=True).validate(page(row), 1)
        self.assertEqual(row, original)
        # An unflagged literal backslash-N is an actual dimension key.
        literal = row.copy()
        literal[24] = 0
        PivotResult(options, export=True).validate(page(literal), 1)
        for index in (18, 19, 24, 25, 26):
            damaged = row.copy()
            damaged[index] = 2 if index < 24 else 1 - row[index]
            if index == 24:
                damaged[17] = None
            with self.subTest(index=index), self.assertRaises(ApiProblem):
                PivotResult(options, export=True).validate(page(damaged), 1)
