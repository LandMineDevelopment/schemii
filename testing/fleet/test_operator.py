"""Offline departure attestations for the isolated operator transition."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from operator_plan import certificate, stopped
from report import Refused


class Proof(unittest.TestCase):
    def test_private_origin_certificate(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            certificate(root, "issuer", True)
            certificate(root, "endpoint")

            def verify(hostname):
                return subprocess.run(
                    [
                        "openssl",
                        "verify",
                        "-x509_strict",
                        "-purpose",
                        "sslserver",
                        "-verify_hostname",
                        hostname,
                        "-CAfile",
                        str(root / "issuer.crt"),
                        str(root / "endpoint.crt"),
                    ],
                    capture_output=True,
                ).returncode

            self.assertEqual(verify("endpoint"), 0)
            self.assertNotEqual(verify("other"), 0)

    def test_departure_must_cover_unchanged_running_identities(self):
        image = "sha256:" + "f" * 64
        ids = ["b" * 64, "a" * 64]
        data = {"apps": [{}, {}], "deployment_id": "fleet"}
        rows = [
            f"launch app-{i} {ident} {image} exited 143 false"
            for i, ident in enumerate(ids)
        ]

        def record(records, prior=ids):
            return stopped(data, "single", "launch", image, prior, records)

        result = record(reversed(rows))
        self.assertEqual(result["epoch"], 2)
        self.assertEqual([entry["container"] for entry in result["stopped"]], ids)
        first, second = rows
        previous = stopped(
            data,
            "cluster",
            "launch",
            image,
            ids[:1],
            [first.replace("app-0", "app-single")],
        )
        self.assertEqual(previous["epoch"], 1)
        self.assertNotEqual(previous["proof"], result["proof"])
        for old, new in (
            ("exited", "running"),
            ("143", "137"),
            ("false", "true"),
            ("launch", "other"),
            (ids[1], "c" * 64),
            (image, "sha256:" + "0" * 64),
            ("app-1", "app-0"),
        ):
            with self.assertRaises(Refused):
                record([first, second.replace(old, new)])
        for invalid in ([first], rows + [second.replace("app-1", "app-2")]):
            with self.assertRaises(Refused):
                record(invalid)
        with self.assertRaises(Refused):
            record(rows, prior=ids[:1])


if __name__ == "__main__":
    unittest.main()
