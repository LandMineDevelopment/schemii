"""No network. Exercise one app against independently changing private Pi offers."""

from io import BytesIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from schemii.common.ai.pi_pool import PROTOCOL, PiClient, RuntimePool
from schemii.common.api.errors import ApiProblem


class ListenerRegistrationTests(unittest.TestCase):
    def test_failed_preflight_releases_only_a_fresh_name(self):
        script = """
            source dev/instances.sh
            instance_root() { :; }
            instance_check_new_project() { :; }
            instance_allocate() { :; }
            project_images() { :; }
            fail() { exit 1; }
            instance_name=pi-test
            instance_resolve start --test-ai-prototype
            touch "$isolated_state"/{start,qa-startup,qa-deployment}.lock
            exit 42
        """
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / ".schemii/isolated"
            state = root / "pi-test"
            for expected in (42, 42, 1):
                if expected == 1:
                    state.mkdir()
                result = subprocess.run(
                    ["bash", "-euc", script],
                    cwd=Path(__file__).resolve().parents[1],
                    env={"instance_directory": str(root)},
                )
                self.assertEqual(result.returncode, expected)
                self.assertEqual(state.exists(), expected == 1)


class PiPoolTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.routes = {str(uuid4()): f"https://pi-{i}.internal" for i in range(3)}
        self.offers = [
            dict(
                protocol=2,
                routeId=route,
                bootId=str(uuid4()),
                draining=False,
                capacity={"work": 2, "login": 32},
                available={"work": 2, "login": 32},
                models=[["openai-codex", f"model-{i}"]],
                refreshProviders=["openai-codex"],
            )
            for i, route in enumerate(self.routes)
        ]
        self.requests = []
        self.pool = RuntimePool(self.directory, "scripted", opener=self.open)
        self.publish(self.routes)

    def publish(self, routes):
        stage = self.directory / "new"
        stage.write_text(json.dumps(routes))
        stage.replace(self.directory / "routes.json")

    def open(self, request, *, timeout):
        self.requests.append(request)
        self.assertEqual(request.get_header("Authorization"), "Bearer scripted")
        if request.selector != "/runtime":
            return BytesIO(b'{"status":"ok"}')
        self.assertIsNone(request.data)
        self.assertLessEqual(timeout, 0.5)
        for i, origin in enumerate(self.routes.values()):
            if request.full_url == origin + "/runtime":
                return BytesIO(json.dumps(self.offers[i]).encode())
        raise AssertionError("unexpected private endpoint")

    def test_three_independent_boots_and_one_bound_control(self):
        contract = json.loads(
            (
                Path(__file__).resolve().parents[1] / "dev/runtime-contract.json"
            ).read_bytes()
        )
        self.assertEqual(PROTOCOL, contract["pi_pool"]["protocol"])
        for i, offer in enumerate(self.offers):
            client = self.pool.select("turn", "instance-codex", f"model-{i}")
            ref = client.runtime
            self.assertEqual(str(ref.route_id), offer["routeId"])
            self.assertEqual(str(ref.boot_id), offer["bootId"])
            stream = client.request("/turns", {"attempt": i}, stream=True)
            self.assertEqual(stream.get_header("Accept"), "application/x-ndjson")
            self.assertEqual(stream.get_header("X-schemii-pi"), ref.identity)
            offer["draining"] = True
            with self.assertRaises(ApiProblem):
                self.pool.select("turn", "openai-codex", f"model-{i}")
            self.requests.clear()
            self.pool.resolve(ref).call(
                "/claims/stop",
                {"operation": "turn", "owner": "one", "id": str(uuid4())},
            )
            self.assertEqual(
                [r.selector for r in self.requests], ["/runtime", "/claims/stop"]
            )
            self.assertEqual(self.requests[-1].get_header("X-schemii-pi"), ref.identity)
            offer["bootId"] = str(uuid4())
            with self.assertRaises(ApiProblem):
                self.pool.resolve(ref)
        with self.assertRaises(ApiProblem):
            self.pool.select("models")
        self.offers[0]["draining"] = False
        self.publish({})
        with self.assertRaises(ApiProblem):
            self.pool.select("login")
        self.publish(self.routes)
        self.assertEqual(
            str(self.pool.select("login").runtime.route_id), self.offers[0]["routeId"]
        )

    def test_capacity_protocol_and_compatibility(self):
        first, second, third = self.offers
        first["protocol"] = 1
        second["available"]["work"] = 0
        third["available"]["login"] = 0
        self.assertEqual(
            str(self.pool.select("login").runtime.route_id), second["routeId"]
        )
        self.assertEqual(
            str(self.pool.select("refresh", "openai-codex").runtime.route_id),
            third["routeId"],
        )
        with self.assertRaises(ApiProblem):
            self.pool.select("refresh", "opencode")
        for key, value in (
            ("routeId", first["routeId"]),
            ("protocol", True),
            ("bootId", ""),
            ("draining", 0),
        ):
            with self.subTest(key=key):
                original, third[key] = third[key], value
                with self.assertRaises(ApiProblem):
                    self.pool.select("turn", "openai-codex", "model-2")
                third[key] = original

    def test_no_dynamic_address_from_user_or_cleartext_on_shared_nodes(self):
        key = self.offers[0]["routeId"]
        self.publish({key: "http://schemii-pi-" + key.replace("-", "") + ":4097"})
        with self.assertRaises(ApiProblem):
            self.pool.select("models")
        rehearsal = RuntimePool(
            self.directory, "scripted", private_rehearsal=True, opener=self.open
        )
        for url in (
            "http://localhost",
            "https://pi.invalid/private",
            "http://schemii-pi-wrong:4097",
        ):
            self.publish({key: url})
            with self.assertRaises(ApiProblem):
                rehearsal.select("models")
        self.assertEqual(self.requests, [])
        alias = "http://schemii-pi-" + key.replace("-", "") + ":4097"
        self.routes[key] = alias
        self.publish({key: alias})
        self.assertEqual(str(rehearsal.select("models").runtime.route_id), key)
        with self.assertRaises(ApiProblem):
            rehearsal.select("models", "unavailable")
        fixed = PiClient(
            "http://ai-prototype-runtime:4097", "scripted", opener=self.open
        )
        fixed.call("/health")
        self.assertIsNone(self.requests[-1].get_header("X-schemii-pi"))
