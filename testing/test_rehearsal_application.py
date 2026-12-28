"""App admission is opt-in, all-or-nothing and independent of peer counts."""

from json import dumps
import os
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
from uuid import UUID, uuid4

from schemii.common.api.runtime import RuntimeConfig
from schemii.fleet import Deployment, Fleet, load_profile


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
            self.assertIsNone(load_profile(self.runtime))
        for field in self.config:
            env = self.config.copy()
            del env[field]
            with self.subTest(field=field), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(RuntimeError):
                    load_profile(self.runtime)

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
                offer = load_profile(self.runtime)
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
                    load_profile(self.runtime)

    def test_governed_profiles_use_the_same_contract(self):
        env = {
            "SCHEMII_SERVING_PROFILE": "cluster",
            "SCHEMII_FLEET_CONFIG": "/etc/warehouse/member.json",
            "SCHEMII_TRUSTED_ORIGINS": "https://analytics.example.net",
            "SCHEMII_AUTH_ENABLED": "1",
            "SCHEMII_PI_DIRECTORY": "/etc/warehouse/runtimes",
        }
        runtime = RuntimeConfig.from_env(
            env
            | {
                "SCHEMII_DEPLOYMENT_MODE": "authenticated",
                "SCHEMII_TARGET_EGRESS_MODE": "internal-only",
                "SCHEMII_ALLOWED_TARGET_HOSTS": "warehouse.db.local",
            }
        )
        deployment = dict(
            deployment_id=str(uuid4()), epoch=19, policy_version="p3", key_version="k12"
        )
        dns = {
            "ingress": "private.ingress.test",
            "owner": f"app-{UUID(self.app['route_id']).hex}.internal",
        }
        member = (
            self.app
            | deployment
            | dict(
                discovery=dns,
                roles=["api", "bulk", "capacity"],
                metadata_budget={"ordinary": 128, "recovery": 12},
            )
        )
        single = env | {"SCHEMII_SERVING_PROFILE": "single"}
        del single["SCHEMII_PI_DIRECTORY"]

        def parse(settings, manifest):
            with (
                patch.dict(os.environ, settings, clear=True),
                patch.object(Path, "read_bytes", return_value=dumps(manifest).encode()),
            ):
                return load_profile(runtime)

        self.assertIs(type(parse(single, deployment)), Deployment)
        offer = parse(env, member)
        self.assertIsInstance(offer, Fleet)
        self.assertEqual(offer.metadata_budget.ordinary, 128)
        self.assertEqual(offer.metadata_budget.control, 8)
        self.assertEqual(offer.discovery.owner, dns["owner"])
        restored = parse(
            env,
            member
            | dict(
                store_authority=str(uuid4()),
                roles=["api", "bulk", "custody"],
                previous=dict(
                    generation=7,
                    epoch=18,
                    route_id=str(uuid4()),
                    incarnation=str(uuid4()),
                ),
            ),
        )
        self.assertEqual(restored.previous.generation, 7)
        for config in (
            env | {"SCHEMII_PRIVATE_REHEARSAL": "1"},
            env | {"SCHEMII_PI_PROTOTYPE_URL": "https://static.internal"},
            env | {"SCHEMII_SERVING_PROFILE": "Cluster"},
            env | {"SCHEMII_FLEET_CONFIG": "member.json"},
            single,
            *({k: v for k, v in env.items() if k != field} for field in env),
        ):
            with self.subTest(config=config), self.assertRaises(RuntimeError):
                parse(config, member)
        for fields in (
            {"epoch": 0},
            {"key_version": ""},
            {"policy_version": " "},
            {"route_id": str(uuid4())},
            {"service_id": str(UUID(int=0))},
            {"metadata_budget": {"recovery": 1}},
            {"roles": ["api", "bulk", "migration"]},
            {"discovery": None},
            {"discovery": dns | {"ingress": "192.168.2.3"}},
            {"discovery": dns | {"ingress": "*.example.net"}},
            {"previous": restored.previous.model_dump(mode="json")},
        ):
            with self.subTest(fields=fields), self.assertRaises(RuntimeError):
                parse(env, member | fields)
        with self.assertRaises(RuntimeError):
            parse(env, deployment)


if __name__ == "__main__":
    main()
