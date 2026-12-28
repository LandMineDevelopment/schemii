"""Check generated public plans and isolated authority without running containers."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID

from plan import ROOT, cluster, credentials, fleet, listener, provision, publish_routes


class Rehearsal(unittest.TestCase):
    def test_independent_members_and_secrets(self):
        contract = json.loads((ROOT / "dev/runtime-contract.json").read_text())
        for app_count, pi_count, ports, single in (
            (1, 1, [8111], False),
            (5, 3, [8112, 8113], False),
            (3, 2, [8114, 8115], True),
        ):
            with (
                self.subTest(members=(app_count, pi_count, len(ports))),
                TemporaryDirectory() as root,
            ):
                state = Path(root)
                (state / "evidence").mkdir()
                credentials(state)
                mounts = dict(
                    snapshots="frozen",
                    writable="work",
                    pin="abc",
                    binding="resource_abc:7",
                )
                data = fleet(
                    app_count,
                    pi_count,
                    ports,
                    mounts["binding"],
                    {"snapshot_id": "notes", "generation": 1},
                    {"writable_id": "mine"},
                )
                plan = cluster(state, data, contract, mounts, ports, single=single)
                services = plan["services"]
                self.assertEqual(
                    [
                        p
                        for service in services.values()
                        for p in service.get("ports", ())
                    ],
                    [f"127.0.0.1:{p}:8443" for p in ports],
                )
                exposed = json.dumps([data, plan])
                for secret in (state / "secrets").iterdir():
                    self.assertNotIn(secret.read_text(), exposed)
                for name, service in services.items():
                    destinations = {v["target"] for v in service.get("volumes", ())}
                    self.assertNotIn("/run/secrets/author_password", destinations)
                    self.assertEqual(
                        "/run/secrets/metadata_migration" in destinations,
                        name == "bootstrap",
                    )
                    self.assertEqual(
                        "/run/schemii/writable" in destinations,
                        name == f"app-{app_count - 1}",
                    )
                    self.assertEqual(
                        "app-ingress" in service["networks"],
                        name.startswith(("app-", "ingress-")),
                    )
                budget = contract["platforms"]["docker"]["metadata_role_budget"]
                roles = {
                    f"schemii_metadata_{k}" for k in budget if k != "administrative"
                }
                if single:
                    roles.add("schemii_metadata_single")
                self.assertTrue(plan["networks"]["database"]["internal"])
                for name, db, logins in (
                    ("metadata-postgres", "schemii", roles),
                    ("demo-postgres", "analytics", {"analyst"}),
                ):
                    server = services[name]
                    self.assertEqual(server["networks"], ["database"])
                    (command,) = server["command"]
                    self.assertIn("--auth-local=peer", command)
                    admission = command.split("exec postgres")[0]
                    users = admission.partition(f"host {db} ")[2]
                    self.assertEqual(
                        set(users.partition(" samenet scram-sha-256")[0].split(",")),
                        logins,
                    )
                for i, app in enumerate(data["apps"]):
                    service = services[f"app-{i}"]
                    config = json.loads((state / f"app-{i}").read_text())
                    self.assertEqual(
                        len(config["immutable"]), 2 if i == app_count - 1 else 0
                    )
                    self.assertIn("/tmp:size=16m,mode=1777", service["tmpfs"])
                    self.assertEqual(
                        service["networks"]["app-ingress"]["aliases"],
                        ["schemii", "schemii-route-" + UUID(app["route_id"]).hex],
                    )
                for routes in (data["pi"], data["pi"][1:] or data["pi"], data["pi"]):
                    publish_routes(state, routes)
                    self.assertEqual(
                        json.loads((state / "pi/routes.json").read_text()),
                        {
                            route: f"http://schemii-pi-{UUID(route).hex}:4097"
                            for route in routes
                        },
                    )
                sql = StringIO()
                with redirect_stdout(sql):
                    provision(state, "metadata-postgres", budget)
                for lane, capacity in budget.items():
                    if lane == "administrative":
                        continue
                    self.assertRegex(
                        sql.getvalue(),
                        rf"CREATE ROLE schemii_metadata_{lane} .* CONNECTION LIMIT {capacity} ",
                    )
                self.assertNotIn("schemii_metadata_administrative", sql.getvalue())

    def test_stream_failure_is_redacted(self):
        from report import Refused
        from verify import check_rows

        data = (
            b'{"type":"start"}\n{"type":"error","code":"working_busy","message":"private"}\n'
            b'{"type":"private"}\n{"type":"error","code":"private"}\n'
        )
        with redirect_stdout(StringIO()) as output, self.assertRaisesRegex(
            Refused, "report_protocol"
        ):
            check_rows(data, "detail")
        report = json.loads(output.getvalue())
        self.assertEqual(report["frames"], ["start", "error", "other", "error"])
        self.assertEqual(report["codes"], ["working_busy", "other"])
        self.assertNotIn("private", output.getvalue())

    def test_proof_log(self):
        base = (ROOT / "dev/ingress/nginx.conf").read_text()
        rendered = listener(base)
        self.assertNotIn("access_log /dev/stdout", rendered)
        self.assertLess(rendered.index("map_hash_bucket_size"), rendered.index("map $"))
        self.assertIn("access_log /proof.log proof if=$record_proof;", rendered)
        self.assertIn('proxy_set_header X-Schemii-Proof "";', rendered)
        self.assertEqual(base.count("proxy_pass "), rendered.count("proxy_pass "))


if __name__ == "__main__":
    unittest.main()
