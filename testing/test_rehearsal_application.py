"""App admission is opt-in, all-or-nothing and independent of peer counts."""

from json import dumps
import os
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
from uuid import uuid4

from schemii.common.api.runtime import RuntimeConfig
from schemii.rehearsal import Rehearsal


class ApplicationAdmission(TestCase):
    def setUp(self):
        self.runtime = RuntimeConfig.from_env(
            {
                "SCHEMII_DEPLOYMENT_MODE": "authenticated",
                "SCHEMII_TARGET_EGRESS_MODE": "internal-only",
                "SCHEMII_ALLOWED_TARGET_HOSTS": "demo-postgres",
                "SCHEMII_AUTH_ENABLED": "1",
            }
        )
        self.config = {
            "SCHEMII_PRIVATE_REHEARSAL": "1",
            "SCHEMII_FLEET_CONFIG": "/run/schemii/fleet.json",
            "SCHEMII_PI_DIRECTORY": "/run/schemii/pi",
            "SCHEMII_AUTH_ENABLED": "1",
        }
        self.app = dict(
            deployment_id=str(uuid4()),
            epoch=1,
            policy_version="fleet-v1",
            key_version="fleet-v1",
            service_id=str(uuid4()),
            route_id=str(uuid4()),
            roles=["api", "bulk"],
            store_authority=None,
            immutable=[],
        )

    def test_no_implicit_activation_or_fallback(self):
        with patch.dict(os.environ, clear=True):
            self.assertIsNone(Rehearsal.load(self.runtime))
        for field in self.config:
            env = self.config.copy()
            del env[field]
            with self.subTest(field=field), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(RuntimeError):
                    Rehearsal.load(self.runtime)

    def test_exact_member_and_resource_manifest(self):
        edition = dict(
            backend="example", profileVersion=1, resourceId="notes", generation=7
        )
        store = self.app | dict(
            immutable=[edition],
            store_authority=str(uuid4()),
            roles=["api", "bulk", "custody"],
        )
        with (
            patch.dict(os.environ, self.config, clear=True),
            patch.object(Path, "read_bytes") as read,
        ):
            for record in (self.app, store):
                read.return_value = dumps(record).encode()
                offer = Rehearsal.load(self.runtime)
                assert offer
                self.assertEqual(str(offer.route_id), record["route_id"])
                self.assertEqual(bool(offer.immutable), bool(record["store_authority"]))
            for fields in (
                {"roles": ["api", "bulk"]},
                {"roles": ["api", "bulk", "custody", "capacity"]},
                {"store_authority": None},
                {"immutable": [edition, edition]},
                {"immutable": [edition | {"generation": True}]},
                {"apps": [self.app]},
            ):
                read.return_value = dumps(store | fields).encode()
                with self.subTest(fields=fields), self.assertRaises(RuntimeError):
                    Rehearsal.load(self.runtime)


if __name__ == "__main__":
    main()
