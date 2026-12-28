"""Opt-in Pi login boundary. Provider tokens never cross the browser API."""

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse

from schemii.common.ai.pi_bindings import PiBindings
from schemii.common.ai.pi_pool import PiClient as PiClient
from schemii.common.api.errors import ApiProblem
from schemii.common.metadata.models import Principal, get_current_principal

router = APIRouter(tags=["ai-prototype"])


def _services(request):
    client = request.app.state.pi_client
    if client is None:
        raise ApiProblem(503, "pi_disabled", "The Pi prototype is not enabled on this server.")
    return client, request.app.state.services.metadata.ai_credentials


@router.get("/ai-prototype", include_in_schema=False)
def page(request: Request):
    _services(request)
    return FileResponse(Path(__file__).parent.parent / "web/assets/pi-prototype.html")


@router.get("/api/v1/ai/prototype/credentials")
def credentials(request: Request, principal: Principal = Depends(get_current_principal)):
    client, store = _services(request)
    client.call("/health")
    return {"credentials": store.list(principal.user_id)}


@router.get("/api/v1/ai/prototype/catalog")
def model_catalog(request: Request, principal: Principal = Depends(get_current_principal)):
    del principal  # Catalog is shared public metadata; route still requires app identity.
    catalog = getattr(request.app.state, "ai_model_catalog", None)
    if catalog is None:
        raise ApiProblem(503, "pi_disabled", "The Pi prototype model catalog is not enabled on this server.")
    return catalog.snapshot()


@router.post("/api/v1/ai/prototype/login")
def login(request: Request, principal: Principal = Depends(get_current_principal)):
    client, store = _services(request)
    record = store.begin_login(principal.user_id, "codex-prototype", "openai-codex")
    result = client.call("/logins", {"owner": principal.user_id,
                         "credentialId": "codex-prototype", "generation": record["generation"]})
    return {"id": result["id"], "status": "pending"}


@router.get("/api/v1/ai/prototype/logins/{login_id}")
def poll(login_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    client, store = _services(request)
    result = client.call("/logins/status", {"owner": principal.user_id, "id": login_id})
    if result.get("status") == "succeeded":
        if isinstance(client, PiBindings):
            saved = client.install(principal.user_id, login_id, store, result)
        else:
            saved = store.install(principal.user_id, result["credentialId"], "openai-codex",
                                result["credential"], result["generation"])
        if not saved:
            raise ApiProblem(409, "pi_login_superseded", "This sign-in was replaced, disconnected, or expired after inactivity. Start a fresh sign-in.")
        # Once encrypted storage owns the credential, remove the login service's
        # short-lived plaintext copy. Generation fencing also defeats overlapping polls.
        try:
            client.call("/logins/cancel", {"owner": principal.user_id, "id": login_id})
        except ApiProblem:
            pass  # The sidecar's bounded login TTL remains the fallback cleanup.
    public = {key: result[key] for key in ("id", "status", "expiresAt", "userCode") if key in result}
    # Never reflect an arbitrary provider-supplied navigation target.
    if result.get("verificationUrl") == "https://auth.openai.com/codex/device":
        public["verificationUrl"] = result["verificationUrl"]
    if result.get("status") == "failed":
        public["message"] = "Sign-in failed or expired. You can start again."
    return public


@router.delete("/api/v1/ai/prototype/logins/{login_id}")
def cancel(login_id: str, request: Request, principal: Principal = Depends(get_current_principal)):
    client, store = _services(request)
    body = {"owner": principal.user_id, "id": login_id}
    if not isinstance(client, PiBindings):
        current = client.call("/logins/status", body)
        store.fence_login(principal.user_id, current["credentialId"], current["generation"])
    client.call("/logins/cancel", body)
    return {"status": "cancelled"}


@router.delete("/api/v1/ai/prototype/credentials")
def disconnect(request: Request, principal: Principal = Depends(get_current_principal)):
    _, store = _services(request)
    runtime = request.app.state.ai_service.runtime
    if runtime is not None:
        runtime.disconnect(principal.user_id, "codex-prototype")
    else:
        store.delete(principal.user_id, "codex-prototype")
    return {"status": "disconnected"}
