"""Durable handoff checks on the DDL lane's authenticated, disposable store."""

WORKSPACES = "/schemii/workspaces"


def reopen(request, source, revision):
    def export(path, current):
        body = dict(format="schemii_portable", expectedDesignRevision=current)
        return request("POST", path + "/design/exports", body)["content"]

    original = request("GET", source + "/design")
    file = dict(content=export(source, revision), name="Detached copy")
    base = WORKSPACES + "/design-import"
    preview = request("POST", base + "/review", file)
    assert preview["designRevision"] == revision
    assert preview["fingerprint"] == original["fingerprint"]
    body = dict(**file, reviewDigest=preview["reviewDigest"], confirm=True)
    saved = request("POST", base + "/confirm", body, 201)
    replay = request("POST", base + "/confirm", body, 409)
    assert replay["error"]["code"] == "design_already_imported"
    path = WORKSPACES + "/" + saved["id"]
    workspace = request("GET", path)
    assert path != source and workspace["name"] == file["name"]
    assert all(workspace.get(key) is None for key in ("connectionId", "database", "namespace", "importSummary"))
    assert workspace["portableWarnings"] == preview["warnings"]
    copy = request("GET", path + "/design")
    assert copy["revision"] == 1
    old, new = (item["content"]["tables"] for item in (original, copy))
    assert old and [table["name"] for table in old] == [table["name"] for table in new]
    assert {t["id"] for t in old}.isdisjoint(t["id"] for t in new)
    again = request("POST", base + "/review", dict(content=export(path, copy["revision"])))
    assert again["fingerprint"] == copy["fingerprint"]
    assert again["counts"] == preview["counts"]
    assert again["warnings"] == preview["warnings"]
    assert request("GET", source + "/design") == original
    return path
