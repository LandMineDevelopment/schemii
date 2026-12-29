"""Author model impact uses a fixed, versioned report read placement."""

from unittest import TestCase
from unittest.mock import Mock, patch

from schemii.common.backends import TargetOperation
from schemii.common.connections.handoff import Action, Intent
from schemii.product_placement import resolve


class ImpactPlacementTest(TestCase):
    def test_impact_uses_the_owned_models_report_grant_and_revision(self):
        sources, cursor, session = Mock(), Mock(), Mock()
        key = "model_" + "0" * 32
        intent = Intent("dashboard.impact", key)
        auth = sources.for_product.return_value
        cursor.fetchone.side_effect = [
            dict(id=key, revision=7, source="provider", connection_id="source"),
            dict(id="source"),
        ]
        with patch(
            "schemii.product_placement.PostgresConnectionRepository.profile_from_row"
        ):
            action = resolve(sources, cursor, "author", session, intent)
        self.assertEqual(cursor.execute.call_args_list[0].args[1], ("author", key))
        self.assertEqual(
            cursor.execute.call_args_list[1].args[1], ("source", ["provider"], "author")
        )
        sources.for_product.assert_called_once_with("schemer")
        call = auth.plan_operation.call_args
        self.assertEqual(call.args, ("author", "source", TargetOperation.REPORT_READ))
        self.assertEqual(call.kwargs["also"], ())
        self.assertEqual(call.kwargs["traits"], frozenset())
        self.assertIs(call.kwargs["write_session"], session)
        assert isinstance(action, Action)
        self.assertEqual(action.revisions, (key, 7))
        self.assertEqual(action.method, "POST")
        self.assertEqual(action.path, f"/api/v1/schemer/dashboards/models/{key}/impact")

    def test_unknown_models_and_extra_route_selectors_cannot_request_a_placement(self):
        sources, cursor = Mock(), Mock()
        cursor.fetchone.return_value = None
        for key, item in (("model", None), ("model", "other"), ("model/other", None)):
            with self.assertRaises(PermissionError):
                resolve(
                    sources,
                    cursor,
                    "viewer",
                    None,
                    Intent("dashboard.impact", key, item),
                )
        sources.for_product.assert_not_called()
        cursor.execute.assert_called_once()
