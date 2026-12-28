"""Exercise the launcher's generated authorities and real HTTP middleware offline."""

import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from schemii.common.api import install_api_middleware
from schemii.common.auth.middleware import AuthenticationMiddleware

LOGIN = "/api/v1/auth/login"
READY = "/api/v1/readiness"
ALIAS = "https://reports.example.test"
PREVIEW = "https://preview.example.test"


def configure(extra="", port="8241"):
    result = subprocess.run(
        [
            "bash",
            "-euc",
            """
            source dev/instances.sh
            fail() { echo "$1" >&2; exit 1; }
            CANONICAL_PORT=8123
            SCHEMII_STACK_ORIGIN=https://localhost:$SCHEMII_TEST_APP_PORT
            instance_public_origins
            echo "$SCHEMII_STACK_TRUSTED_ORIGINS"
            echo "$SCHEMII_STACK_AUTHORITY_MAP"
            """,
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=dict(
            CANONICAL_PREVIEW_ORIGIN=PREVIEW,
            SCHEMII_TEST_APP_PORT=port,
            SCHEMII_PUBLIC_ORIGINS=extra,
        ),
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.splitlines()


class PublicOriginsTests(TestCase):
    def test_exact_launcher_configuration(self):
        origins, mapping = configure(f"{ALIAS}:443,{ALIAS},{ALIAS}:9443")
        self.assertEqual(
            origins,
            f"https://localhost:8241,https://127.0.0.1:8241,{ALIAS},{ALIAS}:9443",
        )
        self.assertIn(f"{ALIAS}:443 reports.example.test;", mapping)
        self.assertIn(f"{ALIAS}:9443 reports.example.test:9443;", mapping)
        self.assertNotIn(PREVIEW, mapping)
        self.assertIn(PREVIEW, configure(port="8123")[0])
        for bad in (
            PREVIEW,
            "https://localhost:8123",
            "https://*",
            ALIAS + "/",
            ALIAS + ":65536",
        ):
            with (
                self.subTest(bad=bad),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                configure(bad)

    def test_public_headers_and_streamed_form(self):
        app = FastAPI()
        app.state.auth = SimpleNamespace(enabled=True)
        app.add_middleware(AuthenticationMiddleware, run_native=self.fail)
        with patch.dict(os.environ, SCHEMII_TRUSTED_ORIGINS=configure(ALIAS)[0]):
            install_api_middleware(app, import_maps=())

        @app.get(READY)
        @app.get("/login")
        async def readiness():
            return {"ok": True}

        @app.post(LOGIN)
        async def login(request: Request):
            return (await request.body()).decode()

        with TestClient(
            app, base_url=ALIAS, follow_redirects=False, client=("127.0.0.1", 45678)
        ) as client:
            redirect = client.get(
                "/login/", headers={"X-Forwarded-Host": "other.example.test"}
            )
            self.assertEqual(redirect.headers["location"], ALIAS + "/login")
            self.assertTrue(redirect.headers["X-Request-ID"])
            for host, status in (
                ("localhost:8241", 200),
                ("localhost", 400),
                ("127.0.0.1:8000", 200),
                ("reports.example.test:9443", 400),
                ("other.example.test", 400),
            ):
                with self.subTest(host=host):
                    self.assertEqual(
                        client.get(READY, headers={"Host": host}).status_code, status
                    )
            for header in ({"Origin": ALIAS + ":443"}, {"Referer": ALIAS + "/app"}):
                result = client.post(LOGIN, content=iter([b"a=", b"b"]), headers=header)
                self.assertEqual(result.json(), "a=b")
            for header in (
                {},
                {"Host": "127.0.0.1:8000", "Origin": ALIAS},
                {"Origin": "https://localhost:8241", "Referer": ALIAS},
                {"Referer": ALIAS + ":9443/page"},
            ):
                with self.subTest(headers=header):
                    status = 400 if "Host" in header else 403
                    self.assertEqual(
                        client.post(LOGIN, headers=header).status_code, status
                    )
