#!/usr/bin/env python3
"""Authenticated API smoke for an explicitly disposable HTTPS fixture."""

import argparse
from http.cookiejar import CookieJar
import json
from pathlib import Path
import re
from runpy import run_path
import ssl
import sys
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPCookieProcessor, HTTPSHandler

ROOT = Path(__file__).resolve().parents[1]
if TYPE_CHECKING:
    from testing.provision import Client as QAClient
else:
    QAClient = run_path(str(ROOT / "testing/provision.py"))["Client"]

demo = run_path(str(ROOT / "dev/demo/prepare.py"))
EXPLORE = json.loads((ROOT / "testing/load/fixture-spec.json").read_text())["explore"]
CAPABILITIES = {"schemii:access", "schemoo:access", "schemer:access", "schemer:author"}


class SmokeError(RuntimeError):
    """A fixed diagnostic which never contains server content or fixture secrets."""


def require(condition, message):
    if not condition:
        raise SmokeError(message)


def matches(record, **fields):
    # Boolean fields must never accept numeric 0 or 1.
    return all(type(record.get(key)) is type(value) and record[key] == value
               for key, value in fields.items())


def find(records, **fields):
    return next((item for item in records if matches(item, **fields)), {})


def https_origin(value):
    try:
        origin = urlsplit(value)
        _ = origin.port
        valid = (origin.scheme == "https" and origin.hostname and origin.netloc
                 and not any((origin.username, origin.password, origin.path, origin.query, origin.fragment))
                 and not re.search(r"[\s\\]", value))
    except ValueError:
        valid = False
    require(valid, "Supply an exact HTTPS origin without a path or credentials")
    return value


def fixture_document(path, origin):
    fixture = json.loads(demo["read_private"](path))
    require(isinstance(fixture, dict), "The smoke fixture must be an object")
    require(matches(fixture, format="schemii-runtime-api-smoke-v1", disposable=True, origin=origin),
            "A disposable smoke fixture bound to this exact origin is required")
    prefixes = dict(connection_id="pg", workspace_id="ws", model_id="model", dashboard_id="dashboard")
    for key, prefix in prefixes.items():
        value = fixture.get(key)
        require(isinstance(value, str) and re.fullmatch(prefix + r"_[0-9a-f]{32}", value),
                "The smoke fixture contains an invalid resource identity")
    for key in ("user_id", "database", "namespace"):
        require(isinstance(fixture.get(key), str) and fixture[key], "The smoke fixture identity is incomplete")
    credentials = fixture.get("credentials")
    require(isinstance(credentials, dict) and set(credentials) == {"username", "password"}
            and all(isinstance(item, str) and item for item in credentials.values()),
            "The smoke fixture needs explicit test-account credentials")
    return fixture


class Client(QAClient):
    def __init__(self, origin, *, ca_file=None):
        self.base = https_origin(origin)
        self.opener = build_opener(
            HTTPCookieProcessor(CookieJar()),
            HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)),
            demo["NoRedirect"](),
        )

    def call(self, method, path, payload=None, expected=200):
        try:
            return super().call(method, path, payload, expected)
        except Exception:
            raise SmokeError("An authenticated smoke HTTPS request failed") from None


def smoke(client, fixture):
    owner, credentials = fixture["user_id"], fixture["credentials"]
    connection, workspace = fixture["connection_id"], fixture["workspace_id"]
    model, dashboard = fixture["model_id"], fixture["dashboard_id"]
    database, namespace = fixture["database"], fixture["namespace"]
    target = dict(connectionId=connection, database=database, namespace=namespace)

    def read(path, message="Unexpected smoke response", **fields):
        result = client.call("GET", "/api/v1/" + path)
        require(matches(result, **fields), message)
        return result

    read("readiness", "Durable PostgreSQL readiness failed",
         ready=True, persistence="durable", metadata="postgresql")
    read("auth/status", "A pre-provisioned authenticated disposable fixture is required",
         enabled=True, setup_required=False)
    client.call("GET", "/api/v1/auth/me", expected=401)
    # Even a failed login may have set a session cookie.
    try:
        identity = client.login(credentials)
        require(matches(identity.get("user", {}), id=owner, username=credentials["username"])
                and CAPABILITIES <= set(identity.get("capabilities", [])),
                "The smoke account identity or access changed")
        require(read("auth/me").get("user", {}).get("id") == owner, "The authenticated session identity changed")
        read("session", "The authenticated durable session is unavailable",
             userId=owner, authenticationSource="session", ephemeral=False)
        source = find(read("connections")["connections"], id=connection)
        require(matches(source, ownerId=owner, ownership="user", database=database),
                "The smoke target connection is not owned by this account")
        tested = client.call("POST", f"/api/v1/connections/{connection}/test", {})
        require(matches(tested, ok=True, database=database), "Target PostgreSQL readiness failed")

        root = f"schemii/workspaces/{workspace}"
        read(root, "The smoke workspace target changed", id=workspace, **target)
        listing = read(root + "/relations?pageSize=250", "The smoke orders catalog is unavailable",
                       workspaceId=workspace)
        relation = find(listing.get("relations", []), name="orders", kind="table")
        ref = relation.get("ref", "")
        require(isinstance(ref, str) and re.fullmatch(r"rel_[A-Za-z0-9_-]{16,256}", ref),
                "The smoke orders catalog is unavailable")
        page = read(f"{root}/relations/{ref}/rows?pageSize=5", "The smoke orders fixture has no readable rows",
                    workspaceId=workspace, relationRef=ref)
        require(page.get("rows"), "The smoke orders fixture has no readable rows")

        query = urlencode(dict(connection_id=connection, namespace=namespace))
        catalog = read("schemoo/catalog?" + query, "The Schemoo catalog target changed",
                       database=database, namespace=namespace)
        require(find(catalog.get("tables", []), name="orders"), "The Schemoo catalog target changed")
        model_error = "The smoke model ownership or source changed"
        saved = read(f"schemoo/models/{model}", model_error, id=model, ownerId=owner, **target)
        require(isinstance(saved.get("revision"), int), model_error)
        body = {"expectedRevision": saved["revision"], "explore": EXPLORE}
        plan = client.call("POST", f"/api/v1/schemoo/models/{model}/plan", body)
        require(isinstance(plan.get("sql"), str) and plan["sql"], "The Schemoo model plan is unavailable")

        dashboard_error = "The smoke dashboard ownership or model changed"
        report = read(f"schemer/dashboards/{dashboard}", dashboard_error, id=dashboard, ownerId=owner, modelId=model)
        require(report.get("tiles"), dashboard_error)
        result = client.call("POST", "/api/v1/schemer/query", {"modelId": model, **body})
        rows = result.get("rows")
        require(result.get("columns") and isinstance(rows, list) and 0 < len(rows) <= EXPLORE["limit"],
                "The bounded Schemer query returned no valid fixture rows")
    finally:
        try:
            client.logout()
            client.call("GET", "/api/v1/auth/me", expected=401)
        except Exception:
            raise SmokeError("Smoke session cleanup failed; inspect the private disposable fixture") from None
    return {
        "passed": True,
        "scope": "authenticated-runtime-api",
        "families": ["auth", "common", "schemii", "schemoo", "schemer"],
        "session_cleanup": "verified",
        "lifecycle_acceptance": "pending",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--fixture", type=Path, required=True, help="Private mode-600 disposable fixture manifest")
    parser.add_argument("--ca-file", type=Path, help="CA for an owned self-signed HTTPS fixture; otherwise system trust")
    parser.add_argument("--disposable", action="store_true", required=True,
                        help="Confirm this deployment and account are test-owned/disposable")
    args = parser.parse_args(argv)
    try:
        origin = https_origin(args.origin)
        fixture = fixture_document(args.fixture, origin)
        print(json.dumps(smoke(Client(origin, ca_file=args.ca_file), fixture)))
        return 0
    except SmokeError as error:
        print("Runtime API smoke: " + str(error), file=sys.stderr)
    except Exception:
        print("Runtime API smoke failed; check the disposable fixture prerequisites and private evidence", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
