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
    assert 'data-ui-icon="database"' in response.text
    assert 'id="table-inspector-toggle"' in response.text
    assert 'id="table-data-tools-button"' in response.text
    assert 'id="inspector-data-workspace"' in response.text
    assert 'id="show-inspector-rows"' in response.text
    assert 'id="show-inspector-console"' in response.text
    assert 'id="maximize-inspector-data"' in response.text
    assert 'id="review-migration-button"' in response.text
    assert 'id="connection-impact-dialog"' in response.text
    assert 'id="connection-impact-list"' in response.text
    assert 'id="delete-reviewed-connection"' in response.text
    assert 'id="introduction-button"' in response.text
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


def test_assistant_exposes_legacy_quality_controls_and_safe_rich_messages() -> None:
    web = files("schemii.schemii").joinpath("web")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    source = web.joinpath("assets", "ai-assistant.js").read_text(encoding="utf-8")
    styles = web.joinpath("assets", "ai-assistant.css").read_text(encoding="utf-8")

    for control_id in (
        "ai-assistant-model",
        "ai-assistant-permissions",
        "ai-assistant-history",
        "ai-assistant-new",
        "ai-assistant-settings",
        "ai-settings-dialog",
        "ai-provider-list",
        "ai-history-dialog",
    ):
        assert f'id="{control_id}"' in index
    assert 'data-ui-icon="history"' in index
    assert 'data-ui-icon="new-chat"' in index
    assert 'data-ui-icon="settings"' in index
    markdown = files("schemii.common").joinpath("web", "assets", "ai-markdown.js").read_text(encoding="utf-8")
    assert 'import { renderMarkdown } from "#common/ai-markdown.js"' in source
    assert "function renderMarkdown(source)" in markdown
    assert "document.createTextNode" in markdown
    assert 'event.key === "Enter" && !event.shiftKey && !event.isComposing' in source
    assert "elements.form.requestSubmit()" in source
    assert "activity?after=${activitySequence}" in source
    assert 'requestJson("/api/v1/ai/prototype/login"' in source
    assert '/api/v1/ai/prototype/logins/${encodeURIComponent(login.id)}' in source
    assert '/api/v1/ai/credentials/${encodeURIComponent(provider.id)}' in source
    assert 'Cancel sign-in' in source
    assert 'acknowledgeProviderDataPolicy: true' in source
    assert 'window.confirm' in source
    assert '/api/v1/schemii/ai/chats/${chatId}/stream' in source
    shared_presentation = files("schemii.common").joinpath("web", "assets", "ai-presentation.js").read_text(encoding="utf-8")
    shared_styles = files("schemii.common").joinpath("web", "assets", "ai-chat.css").read_text(encoding="utf-8")
    assert 'createMessageNode(message' in source
    assert 'Temporary · not saved' in shared_presentation
    assert '/assets/common/ai-chat.css' in styles
    assert 'grid-template-areas: "head" "context" "notice" "body" "composer"' in shared_styles
    shared_activity = files("schemii.common").joinpath("web", "assets", "ai-activity.js").read_text(encoding="utf-8")
    model_assistant = files("schemii.common").joinpath("web", "assets", "model-assistant.js").read_text(encoding="utf-8")
    model_styles = files("schemii.common").joinpath("web", "assets", "model-assistant.css").read_text(encoding="utf-8")
    assert 'from "#common/ai-activity.js"' in source
    assert 'from "./ai-activity.js"' in model_assistant
    assert 'renderAiActivity(activityRun, { existing' in source
    assert 'renderAiActivity(activityRun, { existing' in model_assistant
    assert '/assets/common/ai-chat.css' in model_styles
    assert "index < 25" in shared_activity
    assert "card.dataset.stages !== signature" in shared_activity
    assert 'stop.dataset.cancelTurn = run.turnId' in shared_activity
    for animation in ("ai-dot-wave", "ai-text-shimmer", "ai-stage-pulse"):
        assert f"@keyframes {animation}" in shared_styles
        assert f"@keyframes {animation}" not in styles
        assert f"@keyframes {animation}" not in model_styles
    assert "prefers-reduced-motion" in shared_styles
    assert ".ai-markdown-table" in shared_styles


def test_index_access_method_uses_the_complete_styled_selector() -> None:
    index = (
        files("schemii.schemii")
        .joinpath("web", "index.html")
        .read_text(encoding="utf-8")
    )
    match = re.search(
        r'<select class="design-select" id="design-index-method"[^>]*>(.*?)</select>',
        index,
    )

    assert match is not None
    assert re.findall(r'<option value="([^"]+)">([^<]+)</option>', match.group(1)) == [
        ("btree", "B-tree · default"),
        ("hash", "Hash"),
        ("gist", "GiST"),
        ("spgist", "SP-GiST"),
        ("gin", "GIN"),
        ("brin", "BRIN"),
    ]
    assert "postgres-index-methods" not in index


def test_designed_tables_are_edited_directly_in_the_table_inspector() -> None:
    web = files("schemii.schemii").joinpath("web")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    source = web.joinpath("assets", "app.js").read_text(encoding="utf-8")
    assert 'href="assets/workspace-inspector.css"' in index
    styles = web.joinpath("assets", "workspace-inspector.css").read_text(encoding="utf-8")

    inspector = index[index.index('<aside class="inspector'):index.index("</aside>", index.index('<aside class="inspector'))]
    assert 'id="inspector-table-form"' in inspector
    assert 'id="inspector-table-name"' in inspector
    assert 'id="inspector-design-columns"' in inspector
    assert 'id="save-inspector-table-button"' in inspector
    assert 'id="edit-table-button"' not in index
    editor = web.joinpath("assets", "table-editor.js").read_text(encoding="utf-8")
    assert 'from "./table-editor.js"' in source
    assert "submitInspectorTable" in editor
    assert "designColumnValues(elements.inspectorDesignColumns)" in editor
    assert "showTableDetails: !desired" in source
    assert ".inspector-table-savebar { position: sticky" in styles
    assert ".inspector.is-editable" in styles


def test_api_route_opens_the_unified_system_map_with_its_api_lens(api: TestClient) -> None:

    response = api.get("/api-map")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert '<script type="module" src="/assets/system-map.js"></script>' in response.text
    assert 'href="/assets/ui.css"' in response.text
    assert 'href="/assets/api-map.css"' in response.text
    assert 'href="/assets/system-map.css"' in response.text
    assert 'id="system-shell"' in response.text
    assert 'id="browse-select"' in response.text
    assert '<option value="e2e">Request journeys</option>' in response.text
    assert '<option value="api">API routes</option>' in response.text
    assert '<option value="internals">Internal components</option>' in response.text
    assert '<option value="database">Database operations</option>' in response.text
    assert 'class="lens-switch' not in response.text
    assert 'id="flow-list"' in response.text
    assert 'id="source-inspector"' in response.text
    assert "http://" not in response.text
    assert "https://" not in response.text

    head = api.head("/api-map")
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-type"].startswith("text/html")

    schema = api.get("/openapi.json").json()
    assert "/api-map" not in schema["paths"]


def test_database_route_opens_the_same_unified_system_map(api: TestClient) -> None:

    response = api.get("/db-map")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert '<script type="module" src="/assets/system-map.js"></script>' in response.text
    assert 'href="/assets/ui.css"' in response.text
    assert 'href="/assets/api-map.css"' in response.text
    assert 'href="/assets/system-map.css"' in response.text
    assert 'id="system-shell"' in response.text
    assert 'id="entry-picker-trigger"' in response.text
    assert 'id="entry-dialog"' in response.text
    assert 'id="dialog-entry-search"' in response.text
    assert 'id="show-outcomes"' in response.text
    assert "http://" not in response.text
    assert "https://" not in response.text

    head = api.head("/db-map")
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-type"].startswith("text/html")

    schema = api.get("/openapi.json").json()
    assert "/db-map" not in schema["paths"]


def test_canonical_system_map_is_served_and_hidden_from_openapi(api: TestClient) -> None:

    response = api.get("/system-map")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert '<script type="module" src="/assets/system-map.js"></script>' in response.text
    assert 'id="system-workspace"' in response.text
    assert 'id="journey-tabs"' in response.text
    assert 'id="journey-track"' in response.text
    assert 'id="flow-search"' in response.text
    assert 'id="close-source-inspector"' in response.text
    assert "/system-map" not in api.get("/openapi.json").json()["paths"]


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


def test_column_type_editor_uses_the_shared_searchable_selector() -> None:
    web = files("schemii.schemii").joinpath("web")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    app = web.joinpath("assets", "table-editor.js").read_text(encoding="utf-8")

    assert 'href="/assets/common/searchable-select.css"' in index
    assert 'from "/assets/common/searchable-select.js"' in app
    assert 'dataset: { designColumnType: "" }' in app
    assert 'placeholder: "Search types"' in app
    assert 'className: "design-type-modifiers"' in app
    assert "composePostgresTypeModifier" in app


def test_source_derived_change_cues_follow_workspace_section_colors() -> None:
    web = files("schemii.schemii").joinpath("web")
    common = files("schemii.common").joinpath("web", "assets")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    app = web.joinpath("assets", "app.js").read_text(encoding="utf-8")
    styles = common.joinpath("transient-cue.css").read_text(encoding="utf-8")

    assert 'data-change-scope="schema"' in index
    assert 'data-change-scope="views"' in index
    assert 'data-change-scope="sql"' in index
    assert 'from "/assets/common/transient-cue.js"' in app
    assert 'from "/assets/common/change-transition.js"' in app
    assert 'from "./design-change.js"' in app
    assert 'tone: "blue"' in app
    assert '[data-change-cue-tone="amber"]' in styles
    assert '[data-change-cue-tone="purple"]' in styles
    assert '[data-change-cue-tone="blue"]' in styles
    assert "animation: change-cue-pulse .85s ease-out forwards" in styles
    assert "border-radius: var(--change-cue-radius, 5px)" in styles
    assert "0 0 0 2px rgba(var(--change-cue-rgb), 1)" in styles
    assert index.index('href="assets/app.css"') < index.index(
        'href="/assets/common/transient-cue.css"'
    )


def test_views_use_compact_context_specific_empty_states() -> None:
    assets = files("schemii.schemii").joinpath("web", "assets")
    catalog = assets.joinpath("catalog.js").read_text(encoding="utf-8")
    styles = assets.joinpath("workspace-browser.css").read_text(encoding="utf-8")

    assert 'className: "view-list-empty"' in catalog
    assert 'emptyPanel("0", "No matching views"' not in catalog
    assert ".view-detail.is-empty { display: grid; place-items: center; }" in styles


def test_catalog_browser_rows_keep_their_content_height_when_scrolling() -> None:
    styles = (
        files("schemii.schemii")
        .joinpath("web", "assets", "workspace-browser.css")
        .read_text(encoding="utf-8")
    )

    assert ".catalog-browser-list { display: grid;" in styles
    assert "grid-auto-rows: max-content" in styles


def test_postgres_workspace_open_is_idempotent_and_source_derived() -> None:
    web = files("schemii.schemii").joinpath("web")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    app = web.joinpath("assets", "app.js").read_text(encoding="utf-8")
    api = web.joinpath("assets", "api.js").read_text(encoding="utf-8")

    assert '<option value="detached">Local design · no database</option>' in index
    assert '<option value="postgres">PostgreSQL-backed design</option>' in index
    assert 'option value="live"' not in index
    assert "Database permissions determine which operations are allowed." in index
    assert "Open database schema" in app
    assert "Reads and migrations use the permissions granted" in app
    assert "openPostgresWorkspace" in app
    assert "schemii/workspaces/postgres" in api
    assert "listConnectionNamespaces" in api
    assert "design/imports" not in api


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


def test_frontend_uses_only_the_active_same_origin_api_contract() -> None:
    api_source = (
        files("schemii.schemii")
        .joinpath("web", "assets", "api.js")
        .read_text(encoding="utf-8")
    )

    assert 'const API_ROOT = "/api/v1";' in api_source
    http_source = files("schemii.common").joinpath("web", "assets", "http.js").read_text(encoding="utf-8")
    assert 'import { requestJson } from "#common/http.js"' in api_source
    assert "credentials: \"same-origin\"" in http_source
    assert "cache: \"no-store\"" in http_source
    assert "http://" not in api_source
    assert "https://" not in api_source


def test_shared_frontend_entrypoints_use_the_csp_authorized_import_map(api: TestClient):
    from schemii.common.frontend import COMMON_IMPORT_MAP
    from schemii.common.api.middleware import IMPORT_MAP_DIGEST

    documents = [
        files("schemii.schemii").joinpath("web", name)
        for name in ("index.html", "system-map.html", "api-map.html", "db-map.html")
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


def test_available_products_share_one_navigation_contract() -> None:
    schemii_web = files("schemii.schemii").joinpath("web")
    schemoo_web = files("schemii.schemoo").joinpath("web")
    common_assets = files("schemii.common").joinpath("web", "assets")
    schemii_html = schemii_web.joinpath("index.html").read_text(encoding="utf-8")
    schemoo_html = schemoo_web.joinpath("index.html").read_text(encoding="utf-8")
    schemii_source = schemii_web.joinpath("assets", "app.js").read_text(encoding="utf-8")
    schemoo_source = schemoo_web.joinpath("prototype.js").read_text(encoding="utf-8")
    navigation = common_assets.joinpath("product-navigation.js").read_text(encoding="utf-8")

    assert schemii_html.count('id="product-navigation"') == 1
    assert schemoo_html.count('id="product-navigation"') == 1
    assert 'activeProduct: "schemii"' in schemii_source
    assert 'activeProduct: "schemoo"' in schemoo_source
    assert '{ id: "schemii", name: "Schemii", description: "Schema design", href: "/" }' in navigation
    assert '{ id: "schemoo", name: "Schemoo", description: "Semantic models", href: "/schemoo" }' in navigation
    assert '{ id: "schemer", name: "Schemer", description: "Analytics dashboards", href: "/schemer" }' in navigation


def test_api_map_uses_only_the_live_same_origin_openapi_contract() -> None:
    map_source = (
        files("schemii.schemii")
        .joinpath("web", "assets", "api-map.js")
        .read_text(encoding="utf-8")
    )

    assert 'fetch("/openapi.json"' in map_source
    assert 'credentials: "same-origin"' in map_source
    assert 'cache: "no-store"' in map_source
    assert "http://" not in map_source
    assert "https://" not in map_source


def test_db_map_uses_only_same_origin_source_inspection() -> None:
    map_source = (
        files("schemii.schemii")
        .joinpath("web", "assets", "db-map.js")
        .read_text(encoding="utf-8")
    )

    assert 'fetchInspection("/_developer/database"' in map_source
    assert 'fetchInspection("/_developer/routes"' in map_source
    assert 'credentials: "same-origin"' in map_source
    assert 'cache: "no-store"' in map_source
    assert "http://" not in map_source
    assert "https://" not in map_source


def test_system_map_joins_only_same_origin_source_documents() -> None:
    map_source = (
        files("schemii.schemii")
        .joinpath("web", "assets", "system-map.js")
        .read_text(encoding="utf-8")
    )

    assert 'fetchDocument("/_developer/inspection"' in map_source
    assert 'fetchDocument("/_developer/system"' not in map_source
    assert 'fetchDocument("/_developer/routes"' not in map_source
    assert 'fetchDocument("/_developer/database"' not in map_source
    assert 'fetchDocument("/openapi.json"' not in map_source
    assert 'credentials: "same-origin"' in map_source
    assert 'cache: "no-store"' in map_source
    assert "http://" not in map_source
    assert "https://" not in map_source


def test_api_map_route_stages_use_the_dense_summary_contract() -> None:
    assets = files("schemii.schemii").joinpath("web", "assets")
    map_source = assets.joinpath("api-map.js").read_text(encoding="utf-8")
    map_styles = assets.joinpath("api-map.css").read_text(encoding="utf-8")

    assert 'className: "stage-summary-heading"' in map_source
    assert '"data-ui-tooltip-overflow": meta' in map_source
    assert '"data-ui-tooltip-touch": "true"' in map_source
    assert 'className: "stage-detail-section stage-body-section"' in map_source
    assert 'textContent: `${item.mediaType} · contract shape`' in map_source
    assert '"Transport parameters · none"' in map_source
    assert ".stage-summary-heading { display: flex" in map_styles
    assert ".route-stage { position: relative; display: block" in map_styles
    assert ".stage-request .media-contract, .stage-response .media-contract" in map_styles
    assert ".stage-link.ui-icon-button.compact" in map_styles
    assert ".code-toolbar .ui-icon-button.compact" in map_styles


def test_frontends_share_the_visual_component_and_dock_pane_contract() -> None:
    assets = files("schemii.schemii").joinpath("web", "assets")
    common_assets = files("schemii.common").joinpath("web", "assets")
    ui_source = common_assets.joinpath("ui.js").read_text(encoding="utf-8")
    ui_styles = common_assets.joinpath("ui.css").read_text(encoding="utf-8")
    compatibility_source = assets.joinpath("ui.js").read_text(encoding="utf-8")
    compatibility_styles = assets.joinpath("ui.css").read_text(encoding="utf-8")
    app_source = assets.joinpath("app.js").read_text(encoding="utf-8")
    map_source = assets.joinpath("api-map.js").read_text(encoding="utf-8")

    assert "export class DockPane" in ui_source
    assert "export const ICONS" in ui_source
    assert '"/assets/common/ui.js"' in compatibility_source
    assert '@import url("/assets/common/ui.css")' in compatibility_styles
    assert 'data-ui-dock-state="minimized"' in ui_styles
    assert "new DockPane" in app_source
    assert map_source.count("new DockPane") == 1
    assert "getViewportInsets" in assets.joinpath("canvas.js").read_text(encoding="utf-8")


def test_product_utility_controls_use_the_common_icon_registry() -> None:
    web = files("schemii.schemii").joinpath("web")
    assets = web.joinpath("assets")
    common_ui = (
        files("schemii.common")
        .joinpath("web", "assets", "ui.js")
        .read_text(encoding="utf-8")
    )
    compatibility_ui = assets.joinpath("ui.js").read_text(encoding="utf-8")
    console_source = assets.joinpath("sql-console.js").read_text(encoding="utf-8")
    index = web.joinpath("index.html").read_text(encoding="utf-8")

    assert "const ICON_PATHS" in common_ui
    assert "const ICON_PATHS" not in compatibility_ui
    assert 'icon: "edit"' in console_source
    assert '"pin-filled" : "pin"' in console_source
    assert 'data-ui-icon="copy" aria-label="Copy current query"' in index
    assert 'data-ui-icon="delete" aria-label="Clear current query"' in index
    for product_local_glyph in ("✎", "◆", "◇"):
        assert product_local_glyph not in console_source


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
    assert 'icon: "info"' in source
    assert 'label: "How populated physical column reordering preserves data"' in source
    assert 'label: "Why empty-table physical column reordering is optional"' in source


def test_frontends_use_explicit_shared_state_and_text_action_contracts() -> None:
    web = files("schemii.schemii").joinpath("web")
    assets = web.joinpath("assets")
    index = web.joinpath("index.html").read_text(encoding="utf-8")
    map_html = web.joinpath("api-map.html").read_text(encoding="utf-8")
    map_source = assets.joinpath("api-map.js").read_text(encoding="utf-8")
    common_assets = files("schemii.common").joinpath("web", "assets")
    ui_source = common_assets.joinpath("ui.js").read_text(encoding="utf-8")
    ui_styles = common_assets.joinpath("ui.css").read_text(encoding="utf-8")

    assert "export function createStatePanel" in ui_source
    assert "export function renderStatePanel" in ui_source
    assert "export function closeDetailsMenus" in ui_source
    assert ".ui-state > span:first-child" not in ui_styles
    assert ".ui-state.loading > .ui-state__mark" in ui_styles
    assert 'class="ui-state__mark"' in index
    assert map_html.count('class="ui-state__mark"') == 2
    assert 'className: "swagger-link ui-button compact"' in map_source
    assert index.count("ui-button compact") >= 20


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
