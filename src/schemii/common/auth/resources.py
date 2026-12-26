"""Administrator inventory for explicit role-to-report source bindings."""
from fastapi import APIRouter, Depends, Request
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, PostgresConnectionProfile, is_file_id
from .routes import admin, matches_file_source

router = APIRouter(prefix="/api/v1/admin")


@router.get("/resources")
def resources(request: Request, actor=Depends(admin)):
    services, auth = request.app.state.services, request.app.state.auth
    with auth.store.transaction() as state:
        owners = list(state["users"])
    profiles = services.connections.for_product("admin").list(actor)
    files = {item.id: item for item in profiles if is_file_id(item.id)}
    # The existing login list stays PostgreSQL-only. File choices use discovery.
    connections = [
        {"id": item.id, "owner_id": SCHEMII_CONNECTION_OWNER_ID, "ownership": "schemii",
         "name": item.name, "database": item.database, "username": item.username}
        for item in profiles if isinstance(item, PostgresConnectionProfile)
    ]
    dashboards = []
    for owner in owners:
        items = services.dashboards.list(owner)
        if not items:
            continue
        models = {model.id: model for model in services.models.list(owner)}
        for item in items:
            model = models.get(item.model_id)
            if model is None:
                continue
            entry = {"id": item.id, "owner_id": owner, "name": item.name}
            if is_file_id(model.connection_id):
                source = files.get(model.connection_id)
                if not matches_file_source(model, source):
                    continue
                entry.update(source_connection_id=source.id, source_owner_id=source.owner_id)
            dashboards.append(entry)
    return {"connections": connections, "dashboards": dashboards}
