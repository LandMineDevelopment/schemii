"""Verify the managed source label is scoped to the author and fetched only once."""

import unittest
from unittest.mock import Mock, patch

from schemii.schemer import routes
from schemii.schemoo import service


class ReportContextTest(unittest.TestCase):
    def test_file_label_uses_the_authorized_profile_without_exposing_it_to_viewers(
        self,
    ):
        services, principal = Mock(), Mock(user_id="author")
        services.admin_config.console.maximum_statements_per_run = 3
        profile = services.connections.get.return_value
        profile.id = "sqlite_" + "1" * 32
        profile.name = "Archive"
        profile.owner_id = principal.user_id
        profile.database = "generated_snapshot"
        model = services.models.get.return_value
        model.connection_id = profile.id
        model.connection_owner_id = profile.owner_id
        model.database = profile.database
        model.definition.scopes = []
        model.model_dump.side_effect = lambda **options: {"database": model.database}
        for edit in (True, False):
            services.reset_mock()
            with (
                self.subTest(edit=edit),
                patch.object(
                    routes,
                    "prepare_dashboard",
                    return_value=(Mock(), services, {"edit": edit}),
                ),
                patch.object(service, "model_catalog", return_value=Mock(document={})),
                patch.object(routes, "viewer_binding_key", return_value="opaque"),
                patch.object(routes, "viewer_scopes", return_value=[]),
            ):
                context = routes.dashboard_context("notes", Mock(), principal)
                self.assertEqual(context.get("maximumTiles"), 3 if edit else None)
                self.assertEqual(
                    context["model"].get("connectionName"), "Archive" if edit else None
                )
                services.connections.get.assert_called_once_with("author", profile.id)
                services.report_access.check.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
