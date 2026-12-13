import os
import re
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from schemii.main import create_app


@pytest.fixture(scope="module")
def frontend_application() -> FastAPI:
    # Only read mounted documents/assets and the derived OpenAPI schema here.
    # Stateful API, configuration and lifespan checks need their own fresh apps.
    return create_app()


@pytest.fixture
def api(frontend_application: FastAPI) -> Iterator[TestClient]:
    # Keep cookies and request/client state separate for every case. As before,
    # these static contract checks do not enter the application's lifespan.
    client = TestClient(frontend_application, base_url="http://localhost")
    try:
        yield client
    finally:
        client.close()


def test_frontend_is_served_with_browser_security_and_cache_headers(api: TestClient) -> None:

    response = api.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert '<script type="module" src="assets/app.js"></script>' in response.text
    assert 'href="/assets/common/ui.css"' in response.text
    assert 'href="/assets/common/query-story.css"' in response.text
    assert 'href="/assets/common/transient-cue.css"' in response.text
    assert 'href="/system-map"' not in response.text
    assert 'href="/api-map"' not in response.text
    assert 'href="/db-map"' not in response.text
    assert 'data-unavailable="restore-examples"' not in response.text
    assert 'data-unavailable="shutdown"' not in response.text
    assert "<script>" not in response.text

    head = api.head("/")
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-type"].startswith("text/html")


def select_options(html: str, selector: str) -> list[tuple[str, str]]:
    match = re.search(rf'<select\b[^>]*\bid="{selector}"[^>]*>(.*?)</select>', html, re.S)
    assert match is not None, selector
    return re.findall(r'<option\b[^>]*\bvalue="([^"]+)"[^>]*>([^<]+)</option>', match[1])


def test_workspace_modes_and_index_access_methods_are_complete(api: TestClient) -> None:
    page = api.get("/").text
    assert select_options(page, "workspace-mode") == [
        ("detached", "Local design · no database"),
        ("postgres", "PostgreSQL-backed design"),
    ]
    assert "Database permissions determine which operations are allowed." in page
    assert select_options(page, "design-index-method") == [
        ("btree", "B-tree · default"),
        ("hash", "Hash"),
        ("gist", "GiST"),
        ("spgist", "SP-GiST"),
        ("gin", "GIN"),
        ("brin", "BRIN"),
    ]


def test_system_map_routes_share_one_document_and_stay_out_of_openapi(api: TestClient) -> None:
    schema = api.get("/openapi.json").json()
    document = files("schemii.schemii").joinpath("web", "system-map.html").read_text(encoding="utf-8")
    for path in ("/system-map", "/api-map", "/db-map"):
        response = api.get(path)
        assert response.status_code == 200
        assert response.text == document
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-frame-options"] == "DENY"
        assert "default-src 'self'" in response.headers["content-security-policy"]
        assert "connect-src 'self'" in response.headers["content-security-policy"]
        head = api.head(path)
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["content-type"].startswith("text/html")
        assert path not in schema["paths"]

    assert select_options(document, "browse-select") == [
        ("e2e", "Request journeys"),
        ("api", "API routes"),
        ("internals", "Internal components"),
        ("database", "Database operations"),
    ]
    assert "http://" not in document
    assert "https://" not in document


def test_local_prototype_rejects_untrusted_host_headers(api: TestClient) -> None:

    response = api.get("/api/v1/session", headers={"Host": "rebound.attacker.example"})

    assert response.status_code == 400
    assert response.text == "Invalid host header"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "DENY"
    assert len(response.headers["x-request-id"]) == 32


def test_api_documentation_receives_general_browser_safety_headers(api: TestClient) -> None:

    response = api.get("/docs")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"
    assert "content-security-policy" not in response.headers


def test_every_packaged_frontend_asset_is_available_and_revalidated(api: TestClient) -> None:
    assets = files("schemii.schemii").joinpath("web", "assets")
    common_assets = files("schemii.common").joinpath("web", "assets")

    for asset in assets.iterdir():
        if not asset.is_file():
            continue
        response = api.get(f"/assets/{asset.name}")
        assert response.status_code == 200, asset.name
        assert response.headers["cache-control"] == "public, max-age=0, must-revalidate"
        assert response.headers["x-content-type-options"] == "nosniff"

    for asset in common_assets.iterdir():
        if not asset.is_file():
            continue
        response = api.get(f"/assets/common/{asset.name}")
        assert response.status_code == 200, asset.name
        assert response.headers["cache-control"] == "public, max-age=0, must-revalidate"
        assert response.headers["x-content-type-options"] == "nosniff"

    first = api.get("/assets/app.js")
    revalidated = api.get("/assets/app.js", headers={"If-None-Match": first.headers["etag"]})
    assert revalidated.status_code == 304
    assert revalidated.headers["cache-control"] == "public, max-age=0, must-revalidate"


def test_public_asset_variants_preserve_headers_and_revalidate(api: TestClient) -> None:
    path = "/schemer-assets/studio.js"
    compressed = api.get(path, headers={"Accept-Encoding": "br, gzip"})
    headers = compressed.headers
    assert headers["content-encoding"] == "gzip"
    assert headers["vary"] == "Accept-Encoding"
    assert headers["cache-control"] == "public, max-age=0, must-revalidate"
    assert "default-src 'self'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"
    assert int(headers["content-length"]) < len(compressed.content)
    conditional = {"If-None-Match": headers["etag"], "Accept-Encoding": "gzip"}
    unchanged = api.get(path, headers=conditional)
    assert unchanged.status_code == 304
    assert unchanged.headers["vary"] == "Accept-Encoding"
    plain = api.get(path, headers={**conditional, "Accept-Encoding": "gzip;q=0"})
    assert plain.content == compressed.content
    assert plain.headers["etag"] != headers["etag"]
    assert "content-encoding" not in plain.headers
    head = api.head(path, headers={"Accept-Encoding": "gzip"})
    assert head.headers["content-length"] == headers["content-length"]
    assert not head.content
    part = api.get(path, headers={"Range": "bytes=0-15", "Accept-Encoding": "gzip"})
    assert part.status_code == 206
    assert part.content == plain.content[:16]


def test_replacing_a_packaged_script_invalidates_its_gzip_bytes(tmp_path: Path) -> None:
    from schemii.common.frontend import PackagedAssets

    script = tmp_path / "entry.js"
    script.write_bytes(b"a" * 1024)
    modified = script.stat().st_mtime_ns
    application = FastAPI()
    application.mount("/", PackagedAssets(tmp_path))
    with TestClient(application, headers={"Accept-Encoding": "gzip"}) as client:
        first = client.get("/entry.js")
        replacement = tmp_path / "replacement.js"
        replacement.write_bytes(b"b" * 1024)
        os.utime(replacement, ns=(modified, modified))
        replacement.replace(script)
        second = client.get("/entry.js", headers={"If-None-Match": first.headers["etag"]})
        assert second.content == b"b" * 1024
        assert second.headers["etag"] != first.headers["etag"]


def test_change_cue_tones_and_reduced_motion_support(api: TestClient) -> None:
    page = api.get("/").text
    for scope in ("schema", "views", "sql"):
        assert f'data-change-scope="{scope}"' in page
    cues = api.get("/assets/common/transient-cue.css").text
    for tone in ("amber", "purple", "blue"):
        assert f'data-change-cue-tone="{tone}"' in cues
    for stylesheet in (cues, api.get("/assets/common/ai-chat.css").text):
        assert re.search(r"prefers-reduced-motion\s*:\s*reduce[^@]*animation\s*:\s*none", stylesheet)


def test_frontend_does_not_replace_unknown_routes_with_the_app_shell(api: TestClient) -> None:

    response = api.get("/not-a-frontend-route")

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == "not_found"


def test_unavailable_controls_are_backed_by_the_shared_capability_registry() -> None:
    web = files("schemii.schemii").joinpath("web")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    catalog = web.joinpath("assets", "catalog.js").read_text(encoding="utf-8")
    unavailable = web.joinpath("assets", "unavailable.js").read_text(encoding="utf-8")

    registry_matches = re.findall(
        r'^  (?:(?:"([^"]+)")|([a-z][a-z0-9-]*)):\s*\{ title:',
        unavailable,
        re.MULTILINE,
    )
    registry = {quoted or bare for quoted, bare in registry_matches}
    references = set(re.findall(r'data-unavailable="([^"]+)"', index))
    references.update(re.findall(r'unavailableButton\("([^"]+)"', catalog))

    assert references == registry
    assert "restore-examples" not in registry
    assert "shutdown" not in registry


def test_frontend_uses_only_the_active_same_origin_api_contract(api: TestClient) -> None:
    for path in ("/assets/api.js", "/assets/system-map.js"):
        response = api.get(path)
        assert response.status_code == 200
        assert "http://" not in response.text
        assert "https://" not in response.text
    http_source = api.get("/assets/common/http.js").text
    assert 'credentials: "same-origin"' in http_source
    assert 'cache: "no-store"' in http_source


def test_shared_frontend_entrypoints_use_the_csp_authorized_import_map(api: TestClient):
    from schemii.common.frontend import COMMON_IMPORT_MAP
    from schemii.common.api.middleware import IMPORT_MAP_DIGEST

    documents = [
        files("schemii.schemii").joinpath("web", name)
        for name in ("index.html", "system-map.html")
    ] + [
        files("schemii.schemoo").joinpath("web", "index.html"),
        files("schemii.common").joinpath("web", "assets", "pi-prototype.html"),
    ]
    for document in documents:
        html = document.read_text(encoding="utf-8")
        assert re.findall(r'<script type="importmap">(.*?)</script>', html) == [COMMON_IMPORT_MAP]
        assert html.index('type="importmap"') < html.index('type="module"')

    for path in ("/", "/schemoo", "/system-map"):
        policy = api.get(path).headers["content-security-policy"]
        assert f"'sha256-{IMPORT_MAP_DIGEST}'" in policy
        assert "script-src 'self' 'unsafe-inline'" not in policy
    for asset in (
        "dom.js",
        "data-grid.js",
        "graph-viewport.js",
        "http.js",
        "product-navigation.js",
    ):
        assert api.get(f"/assets/common/{asset}").status_code == 200
        assert api.get(f"/assets/{asset}").status_code == 404


def test_system_map_serves_current_modules_and_rejects_retired_assets(api: TestClient) -> None:
    for name in ("api-map", "db-map", "inspection-map", "system-graph", "detail-map", "source-inspection"):
        assert api.get(f"/assets/{name}.js").status_code == 200
    for retired in ("api-graph.js", "db-graph.js", "api-map.css", "db-map.css"):
        assert api.get(f"/assets/{retired}").status_code == 404


def test_physical_column_reorder_help_distinguishes_populated_and_empty_tables() -> None:
    web = files("schemii.schemii").joinpath("web")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    source = web.joinpath("assets", "migration-review.js").read_text(encoding="utf-8")

    assert 'id="migration-rebuild-help"' in index
    assert 'data-rebuild-help-kind="populated" role="dialog" aria-modal="true"' in index
    assert 'data-rebuild-help-kind="empty" role="dialog" aria-modal="true"' in index
    assert "copies its rows to a temporary table inside the connected PostgreSQL database" in index
    assert "More rows take longer to copy and restore" in index
    assert "never stored in the Schemii metadata database" in index
    assert "Your app order is already saved" in index
    assert "verifies that the table is still empty immediately before applying" in index
    assert index.count("constraints, indexes, foreign keys, triggers, and identity values") == 2
    assert 'label: "How populated physical column reordering preserves data"' in source
    assert 'label: "Why empty-table physical column reordering is optional"' in source


def test_schemer_frontend_serves_modules_with_authorized_import_map(api: TestClient):
    from schemii.schemer.frontend import SCHEMER_IMPORT_MAP
    from schemii.common.api.middleware import SCHEMER_IMPORT_MAP_DIGEST

    page = api.get("/schemer")
    assert page.status_code == 200
    assert re.findall(r'<script type="importmap">(.*?)</script>', page.text) == [SCHEMER_IMPORT_MAP]
    assert f"'sha256-{SCHEMER_IMPORT_MAP_DIGEST}'" in page.headers["content-security-policy"]
    assert api.head("/schemer").status_code == 200
    for name in ("studio.js", "studio.css", "report-state.js"):
        assert api.get(f"/schemer-assets/{name}").status_code == 200


@pytest.mark.parametrize("path", ["/", "/schemoo", "/schemer", "/login", "/system-map"])
def test_packaged_pages_revalidate_the_negotiated_document(api: TestClient, path: str) -> None:
    headers = {"Accept-Encoding": "gzip"}
    page = api.get(path, headers=headers)
    assert page.headers["content-encoding"] == "gzip"
    assert int(page.headers["content-length"]) < len(page.content)
    assert api.head(path, headers=headers).headers["content-length"] == page.headers["content-length"]
    headers["If-None-Match"] = f'"old", W/{page.headers["etag"]}'
    unchanged = api.get(path, headers=headers)
    assert unchanged.status_code == 304 and not unchanged.content
    for name in ("etag", "vary", "cache-control", "content-security-policy"):
        assert unchanged.headers[name] == page.headers[name]
    headers["If-Modified-Since"] = page.headers["last-modified"]
    plain = api.get(path, headers={**headers, "Accept-Encoding": "gzip;q=0"})
    assert plain.status_code == 200 and plain.content == page.content
    assert "content-encoding" not in plain.headers
    assert plain.headers["etag"] != page.headers["etag"]
    part = api.get(path, headers={**headers, "Range": "bytes=0-12"})
    assert part.status_code == 206 and part.content == page.content[:13]
