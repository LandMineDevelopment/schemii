"""Offline acceptance for launcher-only roster changes."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID

from plan import ROOT, fleet, listener
from report import Refused
from resize import addresses, configure, indexes, upstream


class Resize(unittest.TestCase):
    def test_public_peers_change_without_losing_owner_routes(self):
        data = fleet(
            4,
            1,
            [8101],
            "resource_abc:3",
            {"snapshot_id": "frozen", "generation": 2},
            {"writable_id": "mine"},
        )
        listeners = listener((ROOT / "dev/ingress/nginx.conf").read_text())
        services = {
            "ingress-0": {"volumes": []},
            "bootstrap": {
                "environment": {
                    "SCHEMII_METADATA_DSN": "db",
                    "SCHEMII_METADATA_PASSWORD_FILE": "role",
                    "SCHEMII_SETUP_TOKEN_FILE": "setup",
                }
            },
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "evidence").mkdir()
            config = root / "nginx.conf"
            config.write_text(listeners)
            configure(root, data, {"services": services})
            updated = config.read_text()
            self.assertIn("include /run/schemii/backends/active.conf;", updated)
            self.assertIn("proxy_pass http://$owner_backend;", updated)
            self.assertNotIn("server schemii:8000", updated)
            self.assertNotIn(
                "SCHEMII_SETUP_TOKEN_FILE", services["upgrade"]["environment"]
            )
            self.assertEqual(
                [
                    v["target"]
                    for v in services["upgrade"]["volumes"]
                    if v["target"].startswith("/run/secrets/")
                ],
                ["/run/secrets/metadata_migration"],
            )
            for ids in [[3], [0, 1, 3], [0, 1, 2, 3], [1, 2, 3], [3]]:
                names = [f"app-{i}" for i in ids]
                roster = upstream(data, indexes(data, names), "a" * 32)
                self.assertNotIn("resolve;", roster)
                for i, app in enumerate(data["apps"]):
                    self.assertEqual(UUID(app["route_id"]).hex in roster, i in ids)
            for invalid in ([], ["app-1", "app-1"], ["app-4"], ["ingress-0"]):
                with self.assertRaises(Refused):
                    indexes(data, invalid)

    def test_replacement_requires_exact_image_and_network_membership(self):
        root = Path("run")
        expected = ["app-0", "app-1"]
        images = dict(zip(expected, ["next", "base"]))
        first = "run app-0 next 10.1.0.2"
        second = "run app-1 base 10.1.0.3"
        self.assertEqual(
            addresses([first, second], root, expected, images),
            {"10.1.0.2:8000": 0, "10.1.0.3:8000": 1},
        )
        for invalid in (
            [first],
            [first, first],
            [first, second, first],
            [first.replace("next", "base"), second],
            [first, second.replace("run", "other")],
            [first, second.replace(".3", ".2")],
        ):
            with self.assertRaises(Refused):
                addresses(invalid, root, expected, images)


if __name__ == "__main__":
    unittest.main()
