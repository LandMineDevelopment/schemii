"""Actionable name conflicts are distinct from stale permission writes."""

import unittest
from secrets import token_urlsafe
from types import SimpleNamespace

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.routes import AccountProvision, RoleInput, save_role
from schemii.common.auth.service import AuthService


class AdminNames(unittest.TestCase):
    def test_duplicate_names_have_specific_non_disclosing_errors(self):
        token = token_urlsafe()
        auth = AuthService(enabled=True, setup_token=token)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(auth=auth)))
        user = AccountProvision(
            username="Alex", display_name="Alex", password=token_urlsafe()
        )
        actor = auth.create_user(user, setup_token=token)["id"]
        with self.assertRaises(ApiProblem) as raised:
            auth.create_user(user.model_copy(update={"username": "ALEX"}), actor=actor)
        self.assertEqual(
            (raised.exception.status_code, raised.exception.code),
            (409, "username_taken"),
        )
        self.assertNotIn("ALEX", raised.exception.message)

        role = RoleInput(name="Analysts")
        save_role(request, role, actor)
        with self.assertRaises(ApiProblem) as raised:
            save_role(request, role, actor)
        self.assertEqual(
            (raised.exception.status_code, raised.exception.code),
            (409, "role_name_taken"),
        )
        self.assertNotIn(role.name, raised.exception.message)
